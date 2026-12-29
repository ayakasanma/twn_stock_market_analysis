"""Tier 1 E2E Feature Tests: F1 (PIT Hardening), F2 (Regression Engine), F3 (Quantitative Diagnostics).

18 opaque-box functional tests (F1=7, F2=6, F3=5) verified exclusively through public
service interfaces, CLI entrypoints, and closed-form mathematical oracles.
"""
from __future__ import annotations

import copy
import math
import shutil
import sqlite3
import tempfile
import unittest
from datetime import date
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from tests_e2e.helpers.contracts import (
    CANONICAL_STRATEGY_IDS,
    REQUIRED_HORIZON_KEYS,
    TW_BUY_COMMISSION_PCT,
    TW_SELL_COMMISSION_PCT,
    TW_SELL_TAX_PCT,
    TW_SLIPPAGE_BPS_PER_SIDE,
    TW_STRESS_COST_PCT,
    VALID_VALUATION_TIERS,
    assert_regression_report_schema,
    assert_sqlite_unchanged,
    import_contract_module,
    load_strict_json,
    require_callable_params,
    require_contract_attr,
    require_repo_file,
    run_python_cli,
    sha256_file,
    snapshot_sqlite_hashes,
    tw_avoidance_return_pct,
    tw_net_long_return_pct,
    wilson_ci95_oracle,
)
from tests_e2e.helpers.synthetic_db import (
    append_future_market_rows,
    create_market_fixture_db,
    create_pit_boundary_db,
    finalize_sqlite_file,
)


def _open_session(db_path: Path):
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    SessionMaker = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    return engine, SessionMaker()


class TestF1PitHardening(unittest.TestCase):
    """F1: Point-in-time (PIT) hardening across all stock selection screeners & backtesters."""

    def test_f1_01_triple_confirm_pit_strict_enforces_revenue_and_eps_lags(self) -> None:
        mod = import_contract_module(self, "backend.services.screening_engine")
        fn = require_contract_attr(self, mod, "screening_triple_confirmation")
        require_callable_params(self, fn, ("pit_strict", "group_map"))

        with tempfile.TemporaryDirectory() as td:
            pit = create_pit_boundary_db(td, as_of="2026-05-14")
            db_path = pit["db_path"]
            as_of_dt = date.fromisoformat(pit["as_of"])

            # Poison stock_theme_cache for 8358 so only injected group_map restores its peer group
            conn = sqlite3.connect(str(db_path))
            try:
                conn.execute(
                    "UPDATE stock_theme_cache SET precise_group = '孤立無關族群' WHERE stock_id = '8358'"
                )
                conn.commit()
            finally:
                conn.close()
            finalize_sqlite_file(db_path)

            engine, db = _open_session(db_path)
            try:
                before_res = fn(
                    db,
                    as_of=as_of_dt,
                    pit_strict=True,
                    group_map=pit["group_map"],
                )
            finally:
                db.close()
                engine.dispose()

            before_ids = {row["stock_id"] for row in before_res}
            # 8358 has filed Apr revenue (+25%, avail May 10) & filed 2025Q4 EPS (+3.2, avail Mar 31);
            # its unfiled May revenue (-80%, avail Jun 10) MUST be ignored under pit_strict=True.
            self.assertIn(
                "8358",
                before_ids,
                "pit_strict=True must include 8358 using filed Apr revenue + 2025Q4 EPS and injected group_map",
            )
            # 2330 has filed 2025Q4 EPS=-0.5 and ONLY unfiled 2026Q1 EPS=+4.2 (avail May 15 > May 14).
            self.assertNotIn(
                "2330",
                before_ids,
                "pit_strict=True must exclude 2330 whose only positive EPS is unfiled 2026Q1 (avail May 15)",
            )

            # Appending future positive rows after as_of must leave historical output identical
            append_future_market_rows(db_path, extra_days=20, seed=777)
            engine2, db2 = _open_session(db_path)
            try:
                after_res = fn(
                    db2,
                    as_of=as_of_dt,
                    pit_strict=True,
                    group_map=pit["group_map"],
                )
            finally:
                db2.close()
                engine2.dispose()

            self.assertEqual(
                [(r["stock_id"], r["ranking_score"]) for r in before_res],
                [(r["stock_id"], r["ranking_score"]) for r in after_res],
                "Future rows appended after as_of leaked into screening_triple_confirmation(pit_strict=True)",
            )

    def test_f1_02_screening_bulk_strict_pit_excludes_friday_tdcc_and_stale_flows(self) -> None:
        mod = import_contract_module(self, "backend.services.screening_bulk")
        bulk_cust_struct = require_contract_attr(self, mod, "bulk_custodian_structure")
        bulk_cust_chg = require_contract_attr(self, mod, "bulk_custodian_change")
        bulk_branch = require_contract_attr(self, mod, "bulk_branch_nets")
        bulk_inst = require_contract_attr(self, mod, "bulk_institutional_nets")
        bulk_kd = require_contract_attr(self, mod, "bulk_kd_cross")

        require_callable_params(self, bulk_cust_struct, ("strict_pit",))
        require_callable_params(self, bulk_cust_chg, ("strict_pit",))
        require_callable_params(self, bulk_branch, ("strict_recency",))
        require_callable_params(self, bulk_inst, ("strict_recency",))
        require_callable_params(self, bulk_kd, ("strict_recency",))

        with tempfile.TemporaryDirectory() as td:
            pit = create_pit_boundary_db(td, as_of="2026-05-14")
            as_of_dt = date.fromisoformat(pit["as_of"])
            friday_dt = date.fromisoformat(pit["friday_date"])

            engine, db = _open_session(pit["db_path"])
            try:
                # Friday TDCC release guard: strict_pit=True MUST exclude date == Friday
                struct_fri = bulk_cust_struct(db, as_of=friday_dt, strict_pit=True)
                self.assertIn("8358", struct_fri)
                self.assertTrue(struct_fri["8358"].get("available"))
                self.assertLess(
                    str(struct_fri["8358"].get("as_of"))[:10],
                    pit["friday_date"],
                    "strict_pit=True must exclude same-day Friday TDCC snapshot released after close",
                )
                self.assertLess(
                    float(struct_fri["8358"]["small_people_change"]),
                    0.0,
                    "Prior-Friday TDCC change for 8358 is negative; positive value indicates Friday leak",
                )

                chg_fri = bulk_cust_chg(db, as_of=friday_dt, strict_pit=True)
                self.assertIn("8358", chg_fri)
                self.assertLess(
                    float(chg_fri["8358"]["delta"]),
                    0.0,
                    "bulk_custodian_change(strict_pit=True) leaked Friday snapshot delta",
                )

                # Fresh vs stale flows & exact Taiwan lot/share units
                inst_res = bulk_inst(db, as_of=as_of_dt, lookbacks=(1, 5, 10), strict_recency=True)
                self.assertIn("8358", inst_res)
                # 8358 on as_of: Foreign (2,000,000 - 500,000) + Trust (600,000 - 100,000) = 2,000,000 shares == 2,000.0 lots
                self.assertAlmostEqual(float(inst_res["8358"][1]), 2000.0, places=3)
                stale_inst_1d = inst_res.get("2382", {}).get(1)
                self.assertIsNone(
                    stale_inst_1d,
                    "strict_recency=True must not carry forward 5-day-stale institutional flow for 2382",
                )

                branch_res = bulk_branch(db, as_of=as_of_dt, lookbacks=(1, 5, 10), strict_recency=True)
                self.assertIn("8358", branch_res)
                # 8358 on as_of: daily_chip net = 400 - 50 = 350.0 lots (NOT divided by 1000)
                self.assertAlmostEqual(float(branch_res["8358"][1]), 350.0, places=3)
                stale_branch_1d = branch_res.get("2382", {}).get(1)
                self.assertIsNone(
                    stale_branch_1d,
                    "strict_recency=True must not carry forward 5-day-stale daily_chip flow for 2382",
                )

                kd_res = bulk_kd(db, as_of=as_of_dt, strict_recency=True)
                self.assertEqual(kd_res.get("8358"), "golden")
                self.assertIsNone(
                    kd_res.get("2382"),
                    "strict_recency=True must not carry forward stale KD cross for 2382",
                )
            finally:
                db.close()
                engine.dispose()

    def test_f1_03_pattern_ranker_pit_invariance_and_readonly_compute(self) -> None:
        mod = import_contract_module(self, "backend.services.pattern_ranker")
        compute_pit = require_contract_attr(self, mod, "compute_pattern_rankings_pit")
        rebuild_cache = require_contract_attr(self, mod, "rebuild_pattern_rank_cache")

        with tempfile.TemporaryDirectory() as td:
            fx_trunc = create_market_fixture_db(
                td,
                start_date="2023-01-03",
                end_date="2026-03-31",
                filename="pat_trunc.db",
            )
            hist_as_of = date.fromisoformat(fx_trunc.as_of)

            # Clone truncated DB and append 40 extreme future trading days
            db_future = Path(td) / "pat_future.db"
            shutil.copy2(fx_trunc.db_path, db_future)
            append_future_market_rows(db_future, extra_days=40, seed=777, extreme_reversals=True)

            # 1) Read-only in-memory PIT computation must not mutate SQLite at all
            hashes_before = snapshot_sqlite_hashes(fx_trunc.db_path)
            eng_a, db_a = _open_session(fx_trunc.db_path)
            try:
                res_a = compute_pit(db_a, hist_as_of, top_n=50)
            finally:
                db_a.close()
                eng_a.dispose()
            assert_sqlite_unchanged(self, hashes_before, fx_trunc.db_path, context="compute_pattern_rankings_pit")

            self.assertIsInstance(res_a, dict)
            self.assertIn("sections", res_a)
            self.assertIn("weighted_rankings", res_a)

            eng_b, db_b = _open_session(db_future)
            try:
                res_b = compute_pit(db_b, hist_as_of, top_n=50)
            finally:
                db_b.close()
                eng_b.dispose()

            self.assertEqual(
                res_a["sections"],
                res_b["sections"],
                "compute_pattern_rankings_pit sections changed after appending future K-line bars",
            )
            self.assertEqual(
                res_a["weighted_rankings"],
                res_b["weighted_rankings"],
                "compute_pattern_rankings_pit weighted_rankings changed after appending future K-line bars",
            )

            # 2) rebuild_pattern_rank_cache(db, as_of=hist_as_of) must also pass end=as_of and match identically
            for db_file in (fx_trunc.db_path, db_future):
                eng_r, db_r = _open_session(db_file)
                try:
                    rebuild_cache(db_r, as_of=hist_as_of, top_n=50)
                finally:
                    db_r.close()
                    eng_r.dispose()

            def _fetch_cache_rows(p: Path) -> list[tuple[Any, ...]]:
                conn = sqlite3.connect(str(p))
                try:
                    return conn.execute(
                        "SELECT timeframe, direction, pattern_id, rank_no, stock_id, ROUND(score, 6) "
                        "FROM pattern_rank_cache WHERE as_of = ? "
                        "ORDER BY timeframe, direction, pattern_id, rank_no",
                        (hist_as_of.isoformat(),),
                    ).fetchall()
                finally:
                    conn.close()

            rows_a = _fetch_cache_rows(fx_trunc.db_path)
            rows_b = _fetch_cache_rows(db_future)
            self.assertGreater(len(rows_a), 0, "Expected non-empty pattern rankings on historical fixture")
            self.assertEqual(
                rows_a,
                rows_b,
                "rebuild_pattern_rank_cache leaked future K-line bars when rebuilding historical as_of",
            )

    def test_f1_04_branch_and_key_branch_pit_disables_mutable_nature_cache(self) -> None:
        bc_mod = import_contract_module(self, "backend.services.branch_classifier")
        kba_mod = import_contract_module(self, "backend.services.key_branch_analyzer")
        kb_stocks_fn = require_contract_attr(self, bc_mod, "key_branch_stocks")
        analyze_kb_fn = require_contract_attr(self, kba_mod, "analyze_stock_key_branches")

        require_callable_params(self, kb_stocks_fn, ("use_nature_cache",))
        require_callable_params(self, analyze_kb_fn, ("use_nature_cache",))

        with tempfile.TemporaryDirectory() as td:
            pit = create_pit_boundary_db(td, as_of="2026-05-14")
            db_path = pit["db_path"]
            as_of_dt = date.fromisoformat(pit["as_of"])

            # Run 1: branch_point_nature is POISONED ('9200' -> 'next_day')
            eng1, db1 = _open_session(db_path)
            try:
                res1_list = kb_stocks_fn(db1, as_of_dt, use_nature_cache=False)
                res1_stock = analyze_kb_fn(db1, "8358", as_of=as_of_dt, use_nature_cache=False)
            finally:
                db1.close()
                eng1.dispose()

            item1 = next((r for r in res1_list if r["stock_id"] == "8358"), None)
            self.assertIsNotNone(item1, "Expected 8358 in key_branch_stocks")
            self.assertFalse(
                item1["next_day_risk"],
                "use_nature_cache=False must ignore poisoned branch_point_nature ('next_day') on accumulating branch 9200",
            )

            # Flip branch_point_nature labels AND append future daily_chip rows after as_of
            conn = sqlite3.connect(str(db_path))
            try:
                conn.execute("UPDATE branch_point_nature SET nature = 'foreign' WHERE securities_trader_id = '9200'")
                conn.execute("UPDATE branch_point_nature SET nature = 'company' WHERE securities_trader_id = '9201'")
                conn.commit()
            finally:
                conn.close()
            append_future_market_rows(db_path, extra_days=15, seed=777)

            # Run 2: MUST produce identical classifications & scores
            eng2, db2 = _open_session(db_path)
            try:
                res2_list = kb_stocks_fn(db2, as_of_dt, use_nature_cache=False)
                res2_stock = analyze_kb_fn(db2, "8358", as_of=as_of_dt, use_nature_cache=False)
            finally:
                db2.close()
                eng2.dispose()

            item2 = next((r for r in res2_list if r["stock_id"] == "8358"), None)
            self.assertEqual(item1, item2, "key_branch_stocks(use_nature_cache=False) drifted after cache/future mutation")

            b1 = {b["securities_trader_id"]: (b.get("nature_tag"), b.get("key_score")) for b in res1_stock["branches"]}
            b2 = {b["securities_trader_id"]: (b.get("nature_tag"), b.get("key_score")) for b in res2_stock["branches"]}
            self.assertIn("9200", b1)
            self.assertEqual(
                b1,
                b2,
                "analyze_stock_key_branches(use_nature_cache=False) drifted after branch_point_nature/future mutation",
            )

    def test_f1_05_valuation_pit_readonly_and_strict_lag_invariance(self) -> None:
        mod = import_contract_module(self, "backend.services.valuation_engine")
        eval_pit = require_contract_attr(self, mod, "evaluate_valuation_pit")

        with tempfile.TemporaryDirectory() as td:
            pit = create_pit_boundary_db(td, as_of="2026-05-14")
            db_path = pit["db_path"]
            as_of_dt = date.fromisoformat(pit["as_of"])

            hashes_before = snapshot_sqlite_hashes(db_path)
            eng1, db1 = _open_session(db_path)
            try:
                val1 = eval_pit(db1, as_of_dt)
            finally:
                db1.close()
                eng1.dispose()
            assert_sqlite_unchanged(self, hashes_before, db_path, context="evaluate_valuation_pit")

            self.assertIsInstance(val1, dict)
            self.assertIn("8358", val1)
            v8358 = val1["8358"]
            tier = v8358.get("valuation_tier") or v8358.get("tier")
            self.assertIn(tier, VALID_VALUATION_TIERS)
            self.assertNotEqual(
                tier,
                "瘋狂",
                "evaluate_valuation_pit leaked poisoned valuation_snapshot tier='瘋狂'",
            )
            self.assertIsNotNone(v8358.get("pe_q5"), "evaluate_valuation_pit missing pe_q5 for 8358")
            self.assertLess(
                float(v8358["pe_q5"]),
                50.0,
                f"evaluate_valuation_pit leaked same-month 2026-05 180.0 monthly_pe trap: pe_q5={v8358['pe_q5']}",
            )
            self.assertIn("eps_grade", v8358)
            self.assertTrue(
                "forward_eps" in v8358 or "forecast_eps" in v8358,
                f"evaluate_valuation_pit entry must contain forward_eps or forecast_eps; got keys={sorted(v8358.keys())}",
            )

            # Mutate valuation_snapshot & append future monthly_pe/capital/revenue/EPS -> must stay identical
            conn = sqlite3.connect(str(db_path))
            try:
                conn.execute("UPDATE valuation_snapshot SET tier = '便宜', forecast_eps = 999.0 WHERE stock_id = '8358'")
                conn.commit()
            finally:
                conn.close()
            append_future_market_rows(db_path, extra_days=25, seed=777)

            eng2, db2 = _open_session(db_path)
            try:
                val2 = eval_pit(db2, as_of_dt)
            finally:
                db2.close()
                eng2.dispose()

            volatile_ts_keys = {"updated_at", "computed_at", "generated_at"}
            snap1 = {k: v for k, v in val1["8358"].items() if k not in volatile_ts_keys}
            snap2 = {k: v for k, v in val2["8358"].items() if k not in volatile_ts_keys}
            self.assertEqual(
                snap1,
                snap2,
                "evaluate_valuation_pit drifted after future rows & valuation_snapshot mutation",
            )

    def test_f1_06_etf_and_entry_signal_pit_isolation(self) -> None:
        etf_mod = import_contract_module(self, "backend.services.etf_holdings_loader")
        es_mod = import_contract_module(self, "backend.services.entry_signal")

        etf_rec = require_contract_attr(self, etf_mod, "etf_recommendations")
        flow_rank = require_contract_attr(self, etf_mod, "stock_flow_ranking")
        top_hold = require_contract_attr(self, etf_mod, "etf_top_holdings_ranking")
        build_es = require_contract_attr(self, es_mod, "build_entry_signals")

        require_callable_params(self, etf_rec, ("as_of",))
        require_callable_params(self, flow_rank, ("as_of",))
        require_callable_params(self, top_hold, ("as_of",))
        require_callable_params(self, build_es, ("valuation_map", "use_nature_cache"))

        with tempfile.TemporaryDirectory() as td:
            pit = create_pit_boundary_db(td, as_of="2026-05-14")
            db_path = pit["db_path"]
            as_of_dt = date.fromisoformat(pit["as_of"])

            injected_val_map = {
                "8358": {
                    "tier": "合理",
                    "valuation_tier": "合理",
                    "eps_grade": "A",
                    "forecast_eps": 6.5,
                    "forward_eps": 6.5,
                    "pe_percentile": 45.0,
                }
            }

            eng1, db1 = _open_session(db_path)
            try:
                rec1 = etf_rec(db1, as_of=as_of_dt)
                flow1 = flow_rank(db1, days=1, only_active=True, as_of=as_of_dt)
                top1 = top_hold(db1, only_active=True, as_of=as_of_dt)
                es1 = build_es(
                    db1,
                    stock_ids=["8358"],
                    as_of=as_of_dt,
                    valuation_map=injected_val_map,
                    use_nature_cache=False,
                )
            finally:
                db1.close()
                eng1.dispose()

            # Future hist+5 trap row gave 2603 50M shares; must NOT appear at as_of=2026-05-14
            top1_ids = {item["stock_id"] for item in top1.get("items", [])}
            flow1_buy_ids = {item["stock_id"] for item in flow1.get("buys", [])}
            self.assertNotIn("2603", top1_ids, "etf_top_holdings_ranking leaked future hist+5 ETF holding")
            self.assertNotIn("2603", flow1_buy_ids, "stock_flow_ranking leaked future hist+5 ETF inflow")

            self.assertEqual(es1["count"], 1)
            item_es1 = es1["items"][0]
            self.assertEqual(
                item_es1.get("valuation_tier"),
                "合理",
                "build_entry_signals must use injected valuation_map instead of poisoned '瘋狂' valuation_snapshot",
            )

            # Append more future rows and re-check exact PIT invariance
            append_future_market_rows(db_path, extra_days=20, seed=777)
            eng2, db2 = _open_session(db_path)
            try:
                rec2 = etf_rec(db2, as_of=as_of_dt)
                flow2 = flow_rank(db2, days=1, only_active=True, as_of=as_of_dt)
                top2 = top_hold(db2, only_active=True, as_of=as_of_dt)
                es2 = build_es(
                    db2,
                    stock_ids=["8358"],
                    as_of=as_of_dt,
                    valuation_map=injected_val_map,
                    use_nature_cache=False,
                )
            finally:
                db2.close()
                eng2.dispose()

            self.assertEqual(rec1["items"], rec2["items"], "etf_recommendations leaked future rows")
            self.assertEqual(flow1["buys"], flow2["buys"], "stock_flow_ranking leaked future rows")
            self.assertEqual(top1["items"], top2["items"], "etf_top_holdings_ranking leaked future rows")
            self.assertEqual(
                item_es1.get("setup_score"),
                es2["items"][0].get("setup_score"),
                "build_entry_signals score drifted after appending future rows",
            )

    def test_f1_07_cost_aware_next_open_backtest_and_pattern_backtest(self) -> None:
        bt_mod = import_contract_module(self, "backend.services.backtest")
        pb_mod = import_contract_module(self, "backend.services.pattern_backtester")

        bt_fn = require_contract_attr(self, bt_mod, "backtest_strong_buy")
        pb_fn = require_contract_attr(self, pb_mod, "run_pattern_rank_backtest")

        require_callable_params(self, bt_fn, ("execution_mode", "apply_costs"))
        require_callable_params(self, pb_fn, ("apply_costs", "include_weighted", "avoidance_for_bearish"))

        with tempfile.TemporaryDirectory() as td:
            pit = create_pit_boundary_db(td, as_of="2026-05-14")
            start_dt = date.fromisoformat(pit["bt_sig_date"])
            end_dt = date.fromisoformat(pit["bt_exit_date_plus1"])

            eng, db = _open_session(pit["db_path"])
            try:
                trades = bt_fn(
                    db,
                    start_dt,
                    end_dt,
                    hold_days=5,
                    min_volume=1000,
                    execution_mode="next_open",
                    apply_costs=True,
                )
                pb_res = pb_fn(
                    db,
                    start_date=start_dt,
                    end_date=start_dt,
                    hold_days=5,
                    min_score=0.0,
                    rank_limit=20,
                    apply_costs=True,
                    include_weighted=True,
                    avoidance_for_bearish=True,
                )
            finally:
                db.close()
                eng.dispose()

            # 1) backtest_strong_buy: 8358 enters at t+1 open=102.0 (NOT signal close=100.0), exits 112.2;
            #    limit-up locked 1901 MUST be skipped.
            trade_ids = [t["stock_id"] for t in trades]
            self.assertIn("8358", trade_ids)
            self.assertNotIn(
                "1901",
                trade_ids,
                "execution_mode='next_open' must skip limit-up locked t+1 open on 1901",
            )
            t8358 = next(t for t in trades if t["stock_id"] == "8358")
            self.assertAlmostEqual(float(t8358["buy_price"]), 102.0, places=2)
            expected_net = tw_net_long_return_pct(102.0, 112.2)
            self.assertAlmostEqual(float(t8358["return_pct"]), expected_net, delta=0.03)

            # 2) run_pattern_rank_backtest: bullish gets full TW net cost; bearish gets pure avoidance (+8.0%)
            groups = pb_res.get("groups") or []
            bull_group = next(
                (g for g in groups if g.get("direction") == "bullish" and g.get("pattern_id") == "bullish_engulfing"),
                None,
            )
            bear_group = next(
                (g for g in groups if g.get("direction") == "bearish" and g.get("pattern_id") == "bearish_engulfing"),
                None,
            )
            self.assertIsNotNone(bull_group, "Expected bullish_engulfing group in pattern backtest")
            self.assertIsNotNone(bear_group, "Expected bearish_engulfing group in pattern backtest")
            self.assertAlmostEqual(float(bull_group["avg_return_pct"]), expected_net, delta=0.03)
            expected_avoid = tw_avoidance_return_pct(100.0, 92.0)
            self.assertAlmostEqual(float(bear_group["avg_return_pct"]), expected_avoid, delta=0.03)
            # include_weighted=True must populate weighted summary or weighted group entries
            has_weighted = (
                "weighted" in pb_res
                or "weighted_summary" in pb_res
                or any("weighted" in str(g.get("pattern_id", "")).lower() for g in groups)
            )
            self.assertTrue(
                has_weighted,
                "include_weighted=True must expose weighted pattern backtest results",
            )


class TestF2RegressionEngine(unittest.TestCase):
    """F2: Unified read-only multi-strategy historical regression engine & CLI."""

    def test_f2_01_python_api_runs_all_canonical_strategies_and_schema(self) -> None:
        mod = import_contract_module(self, "backend.services.strategy_regression")
        run_fn = require_contract_attr(self, mod, "run_full_strategy_regression")

        with tempfile.TemporaryDirectory() as td:
            fx = create_market_fixture_db(td)
            report = run_fn(fx.db_path)
            assert_regression_report_schema(
                self,
                report,
                expected_strategies=CANONICAL_STRATEGY_IDS,
            )
            self.assertEqual(len(CANONICAL_STRATEGY_IDS), 22)
            # Strategy Lab families should be ready on our 6.5y multi-regime market fixture
            ready_sl = [
                sid
                for sid in CANONICAL_STRATEGY_IDS
                if sid.startswith("strategy_lab:") and report["strategies"][sid]["status"] == "ready"
            ]
            self.assertGreaterEqual(
                len(ready_sl),
                7,
                f"Expected at least 7 ready Strategy Lab strategies on 6.5y fixture; got {ready_sl}",
            )

    def test_f2_02_cli_produces_json_and_markdown_reports_exit_zero(self) -> None:
        require_repo_file(self, "scripts/run_strategy_regression.py")
        with tempfile.TemporaryDirectory() as td:
            fx = create_market_fixture_db(td)
            out_dir = Path(td) / "out_regression"
            proc = run_python_cli(
                "scripts/run_strategy_regression.py",
                ["--database", str(fx.db_path), "--output-dir", str(out_dir)],
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"CLI failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
            )
            json_path = out_dir / "regression_report.json"
            md_path = out_dir / "regression_report.md"
            self.assertTrue(json_path.is_file(), "CLI did not create regression_report.json")
            self.assertTrue(md_path.is_file(), "CLI did not create regression_report.md")

            report = load_strict_json(json_path)
            assert_regression_report_schema(self, report, expected_strategies=CANONICAL_STRATEGY_IDS)

            md_text = md_path.read_text(encoding="utf-8")
            self.assertGreater(len(md_text.strip()), 300, "regression_report.md unexpectedly short")
            self.assertIn("annual_high_proximity", md_text)
            self.assertTrue(
                any(tok in md_text for tok in ("1d", "5d", "20d", "T+1")),
                "regression_report.md should reference evaluation horizons",
            )

    def test_f2_03_strict_readonly_preserves_db_wal_shm_sha256(self) -> None:
        mod = import_contract_module(self, "backend.services.strategy_regression")
        run_fn = require_contract_attr(self, mod, "run_full_strategy_regression")
        require_repo_file(self, "scripts/run_strategy_regression.py")

        with tempfile.TemporaryDirectory() as td:
            fx = create_market_fixture_db(td, leave_active_wal=False)
            before = snapshot_sqlite_hashes(fx.db_path)
            self.assertIsNone(before["wal"])
            self.assertIsNone(before["shm"])

            report = run_fn(fx.db_path)
            assert_sqlite_unchanged(self, before, fx.db_path, context="run_full_strategy_regression")
            self.assertEqual(report["database_sha256_before"], before["db"])
            self.assertEqual(report["database_sha256_after"], before["db"])
            self.assertIs(report["database_unchanged"], True)

            out_dir = Path(td) / "out_cli_ro"
            proc = run_python_cli(
                "scripts/run_strategy_regression.py",
                ["--database", str(fx.db_path), "--output-dir", str(out_dir)],
            )
            self.assertEqual(proc.returncode, 0, f"STDERR:\n{proc.stderr}")
            assert_sqlite_unchanged(self, before, fx.db_path, context="run_strategy_regression.py CLI")

    def test_f2_04_multi_horizon_t1_decomposition_and_managed_exits(self) -> None:
        mod = import_contract_module(self, "backend.services.strategy_regression")
        run_fn = require_contract_attr(self, mod, "run_full_strategy_regression")

        with tempfile.TemporaryDirectory() as td:
            fx = create_market_fixture_db(td)
            report = run_fn(fx.db_path)

            ready_entries = [
                entry for entry in report["strategies"].values() if entry["status"] == "ready"
            ]
            self.assertGreater(len(ready_entries), 0)

            for entry in ready_entries:
                horizons = entry["horizons"]
                for hk in REQUIRED_HORIZON_KEYS:
                    self.assertIn(hk, horizons, f"{entry['strategy_id']} missing horizon '{hk}'")
                h1 = horizons["1d"]
                for t1_key in (
                    "close_to_close_hit_rate_pct",
                    "close_to_close_avg_pct",
                    "overnight_gap_avg_pct",
                    "open_to_close_gross_avg_pct",
                    "avg_net_return_pct",
                ):
                    self.assertIn(t1_key, h1, f"{entry['strategy_id']}.horizons['1d'] missing '{t1_key}'")
                    self.assertIsNotNone(h1[t1_key], f"{entry['strategy_id']}.horizons['1d']['{t1_key}'] is None")
                    self.assertTrue(math.isfinite(float(h1[t1_key])))

            # Strategy Lab families (excluding market_view) must report managed_metrics
            for fam_id in ("strategy_lab:breakout", "strategy_lab:annual_high_proximity", "strategy_lab:ma20_pullback"):
                fam_entry = report["strategies"][fam_id]
                self.assertIsInstance(
                    fam_entry["managed_metrics"],
                    dict,
                    f"{fam_id} must expose managed_metrics dict",
                )

            # strategy_lab_variants must list at least all 28 baseline variants
            self.assertGreaterEqual(
                len(report["strategy_lab_variants"]),
                28,
                "strategy_lab_variants must report all predeclared Strategy Lab variants (>= 28)",
            )

    def test_f2_05_subset_strategies_and_date_window_filtering(self) -> None:
        require_repo_file(self, "scripts/run_strategy_regression.py")
        with tempfile.TemporaryDirectory() as td:
            fx = create_market_fixture_db(td)
            out_dir = Path(td) / "out_subset"
            proc = run_python_cli(
                "scripts/run_strategy_regression.py",
                [
                    "--database", str(fx.db_path),
                    "--output-dir", str(out_dir),
                    "--strategies", "strategy_lab:annual_high_proximity,rising_storm",
                    "--start-date", "2024-01-01",
                    "--end-date", "2025-12-31",
                ],
            )
            self.assertEqual(proc.returncode, 0, f"STDERR:\n{proc.stderr}")
            report = load_strict_json(out_dir / "regression_report.json")
            self.assertEqual(
                set(report["strategies"].keys()),
                {"strategy_lab:annual_high_proximity", "rising_storm"},
            )
            for sid, entry in report["strategies"].items():
                dw = entry["data_window"]
                if dw.get("first_date"):
                    self.assertGreaterEqual(str(dw["first_date"])[:10], "2024-01-01", sid)
                if dw.get("last_date"):
                    self.assertLessEqual(str(dw["last_date"])[:10], "2025-12-31", sid)

    def test_f2_06_pit_future_append_invariance_on_regression_report(self) -> None:
        mod = import_contract_module(self, "backend.services.strategy_regression")
        run_fn = require_contract_attr(self, mod, "run_full_strategy_regression")

        with tempfile.TemporaryDirectory() as td:
            fx_a = create_market_fixture_db(
                td,
                start_date="2020-01-02",
                end_date="2025-12-31",
                filename="reg_trunc.db",
            )
            as_of_pin = fx_a.as_of
            db_b = Path(td) / "reg_future.db"
            shutil.copy2(fx_a.db_path, db_b)
            append_future_market_rows(db_b, extra_days=60, seed=777, extreme_reversals=True)

            rep_a = run_fn(fx_a.db_path, as_of=as_of_pin)
            rep_b = run_fn(db_b, as_of=as_of_pin)

            self.assertEqual(rep_a["benchmark"]["horizons"]["5d"], rep_b["benchmark"]["horizons"]["5d"])
            for sid in CANONICAL_STRATEGY_IDS:
                sa = rep_a["strategies"][sid]
                sb = rep_b["strategies"][sid]
                self.assertEqual(
                    sa["data_window"]["signal_count"],
                    sb["data_window"]["signal_count"],
                    f"{sid} signal_count leaked future rows beyond as_of={as_of_pin}",
                )
                if sa["status"] == "ready" and sb["status"] == "ready":
                    self.assertEqual(
                        sa["horizons"]["5d"]["avg_net_return_pct"],
                        sb["horizons"]["5d"]["avg_net_return_pct"],
                        f"{sid} 5d avg_net_return_pct leaked future rows beyond as_of={as_of_pin}",
                    )


class TestF3QuantitativeDiagnostics(unittest.TestCase):
    """F3: Quantitative accuracy, TW cost/stress, benchmark alpha, IC/RankIC & risk diagnostics."""

    def _run_fixture_regression(self, td: str) -> dict[str, Any]:
        mod = import_contract_module(self, "backend.services.strategy_regression")
        run_fn = require_contract_attr(self, mod, "run_full_strategy_regression")
        fx = create_market_fixture_db(td)
        return run_fn(fx.db_path)

    def test_f3_01_tw_cost_and_stress_match_closed_form_oracle(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            report = self._run_fixture_regression(td)
            meth = report["methodology"]
            self.assertAlmostEqual(float(meth["buy_commission_pct"]), TW_BUY_COMMISSION_PCT, places=4)
            self.assertAlmostEqual(float(meth["sell_commission_pct"]), TW_SELL_COMMISSION_PCT, places=4)
            self.assertAlmostEqual(float(meth["sell_tax_pct"]), TW_SELL_TAX_PCT, places=4)
            self.assertAlmostEqual(float(meth["slippage_bps_per_side"]), TW_SLIPPAGE_BPS_PER_SIDE, places=2)
            self.assertAlmostEqual(float(meth["stress_cost_pct"]), TW_STRESS_COST_PCT, places=4)

            checked_long = 0
            checked_avoid = 0
            for sid, entry in report["strategies"].items():
                if entry["status"] != "ready":
                    continue
                h5 = entry["horizons"]["5d"]
                if int(h5.get("sample_count") or 0) == 0:
                    continue
                gross = float(h5["avg_gross_return_pct"])
                net = float(h5["avg_net_return_pct"])
                if entry["direction"] == "long":
                    checked_long += 1
                    cost_drag = gross - net
                    # Multiplicative 10bps/side slippage + 0.585% explicit fees/tax yields ~0.785% drag
                    self.assertGreaterEqual(cost_drag, 0.70, f"{sid} cost drag too small: {cost_drag}")
                    self.assertLessEqual(cost_drag, 0.92, f"{sid} cost drag too large: {cost_drag}")
                    stress = float(h5["stress_avg_net_return_pct"])
                    self.assertAlmostEqual(
                        stress,
                        net - TW_STRESS_COST_PCT,
                        delta=0.02,
                        msg=f"{sid} +0.20% stress return deviates from closed-form oracle",
                    )
                elif entry["direction"] == "avoid":
                    checked_avoid += 1
                    self.assertAlmostEqual(
                        gross,
                        net,
                        delta=1e-5,
                        msg=f"Avoidance strategy {sid} must NOT deduct fabricated short costs",
                    )
                    self.assertIsNone(
                        h5.get("stress_pass"),
                        f"Avoidance strategy {sid} should leave stress_pass as None",
                    )

            self.assertGreater(checked_long, 0, "Expected at least one ready long strategy")
            self.assertGreater(checked_avoid, 0, "Expected at least one ready avoidance strategy")

    def test_f3_02_wilson_ci_profit_factor_and_payoff_invariants(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            report = self._run_fixture_regression(td)
            checked = 0
            for sid, entry in report["strategies"].items():
                if entry["status"] != "ready":
                    continue
                for hk in REQUIRED_HORIZON_KEYS:
                    hm = entry["horizons"][hk]
                    n = int(hm.get("sample_count") or 0)
                    if n <= 0:
                        continue
                    checked += 1
                    wr = float(hm["win_rate_pct"])
                    ci = hm["win_rate_ci95"]
                    self.assertIsInstance(ci, (list, tuple))
                    self.assertEqual(len(ci), 2)
                    lo, hi = float(ci[0]), float(ci[1])
                    self.assertGreaterEqual(lo, 0.0)
                    self.assertLessEqual(lo, wr + 1e-6)
                    self.assertLessEqual(wr, hi + 1e-6)
                    self.assertLessEqual(hi, 100.0)

                    approx_wins = int(round(wr * n / 100.0))
                    o_lo, o_hi = wilson_ci95_oracle(approx_wins, n)
                    self.assertAlmostEqual(lo, o_lo, delta=0.25, msg=f"{sid}.{hk} Wilson CI lower mismatch")
                    self.assertAlmostEqual(hi, o_hi, delta=0.25, msg=f"{sid}.{hk} Wilson CI upper mismatch")

                    worst = float(hm["worst_net_return_pct"])
                    p10 = float(hm["p10_net_return_pct"])
                    med = float(hm["median_net_return_pct"])
                    self.assertLessEqual(worst, p10 + 1e-6, f"{sid}.{hk}: worst > p10")
                    self.assertLessEqual(p10, med + 1e-6, f"{sid}.{hk}: p10 > median")

                    pf = hm.get("profit_factor")
                    if wr >= 100.0:
                        self.assertIsNone(pf, f"{sid}.{hk}: 100% win rate must report profit_factor=None")
                    elif pf is not None:
                        self.assertGreaterEqual(float(pf), 0.0, f"{sid}.{hk}: negative profit_factor")

            self.assertGreater(checked, 0)

    def test_f3_03_benchmark_alpha_and_excess_return_identity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            report = self._run_fixture_regression(td)
            bench = report["benchmark"]
            self.assertTrue(str(bench.get("universe_rule") or "").strip())
            bh = bench["horizons"]
            for hk in REQUIRED_HORIZON_KEYS:
                self.assertIn(hk, bh, f"benchmark.horizons missing '{hk}'")
            for k1 in ("close_to_close_pct", "overnight_gap_pct", "open_to_close_pct"):
                self.assertIn(k1, bh["1d"], f"benchmark.horizons['1d'] missing '{k1}'")
                self.assertTrue(math.isfinite(float(bh["1d"][k1])))

            checked = 0
            for sid, entry in report["strategies"].items():
                if entry["status"] != "ready" or entry["direction"] != "long":
                    continue
                for hk in REQUIRED_HORIZON_KEYS:
                    hm = entry["horizons"][hk]
                    if int(hm.get("sample_count") or 0) <= 0:
                        continue
                    checked += 1
                    net = float(hm["avg_net_return_pct"])
                    b_ret = float(hm["benchmark_return_pct"])
                    excess = float(hm["excess_return_pct"])
                    self.assertAlmostEqual(
                        excess,
                        net - b_ret,
                        delta=0.02,
                        msg=f"{sid}.{hk}: excess_return_pct != avg_net_return_pct - benchmark_return_pct",
                    )
            self.assertGreater(checked, 0)

    def test_f3_04_cross_sectional_ic_rankic_and_quintile_spread(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            report = self._run_fixture_regression(td)
            mv = report["strategies"]["strategy_lab:market_view"]
            self.assertEqual(mv["status"], "ready")
            cs = mv["cross_sectional"]
            self.assertIsInstance(cs, dict, "strategy_lab:market_view must populate cross_sectional IC metrics")

            for key in (
                "pearson_ic",
                "spearman_rank_ic",
                "ic_ir",
                "top_quintile_return_pct",
                "bottom_quintile_return_pct",
                "top_bottom_spread_pct",
                "by_horizon",
            ):
                self.assertIn(key, cs, f"market_view.cross_sectional missing '{key}'")

            p_ic = float(cs["pearson_ic"])
            s_ic = float(cs["spearman_rank_ic"])
            self.assertTrue(-1.0 <= p_ic <= 1.0)
            self.assertTrue(-1.0 <= s_ic <= 1.0)
            self.assertTrue(math.isfinite(float(cs["ic_ir"])))
            self.assertAlmostEqual(
                float(cs["top_bottom_spread_pct"]),
                float(cs["top_quintile_return_pct"]) - float(cs["bottom_quintile_return_pct"]),
                delta=0.02,
            )

            # At least one additional scored/ranked screener must also report cross_sectional metrics
            other_scored = [
                sid
                for sid in ("rising_storm", "seven_factors", "entry_signal", "pattern_rankings")
                if isinstance(report["strategies"][sid].get("cross_sectional"), dict)
            ]
            self.assertGreaterEqual(
                len(other_scored),
                1,
                "Expected at least one scored/ranked screener to emit cross_sectional IC metrics",
            )

    def test_f3_05_petersen_tstat_sleeve_mdd_sharpe_turnover_and_caveats(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            report = self._run_fixture_regression(td)
            checked_ready = 0
            sharpe_present_count = 0
            sortino_present_count = 0
            for sid, entry in report["strategies"].items():
                if entry["status"] != "ready":
                    continue
                checked_ready += 1
                h5 = entry["horizons"]["5d"]
                n5 = int(h5.get("sample_count") or 0)
                exit_days = int(h5.get("exit_day_count") or 0)
                if exit_days >= 2:
                    t_val = h5.get("daily_t_stat")
                    self.assertIsNotNone(t_val, f"{sid} exit_day_count>=2 must compute Petersen daily_t_stat")
                    t_f = float(t_val)
                    self.assertTrue(math.isfinite(t_f))
                    avg_r = float(h5["avg_net_return_pct"])
                    if abs(avg_r) > 1e-3:
                        self.assertEqual(
                            math.copysign(1.0, t_f),
                            math.copysign(1.0, avg_r),
                            f"{sid}: Petersen daily_t_stat sign ({t_f}) must match avg_net_return_pct ({avg_r})",
                        )

                mdd_raw = h5.get("sleeve_max_drawdown_pct")
                if n5 > 0:
                    self.assertIsNotNone(mdd_raw, f"{sid} sample_count>0 must compute sleeve_max_drawdown_pct")
                if mdd_raw is not None:
                    mdd = float(mdd_raw)
                    self.assertGreaterEqual(mdd, -100.0)
                    self.assertLessEqual(mdd, 0.0)

                sharpe_raw = h5.get("annualized_sharpe")
                if sharpe_raw is not None:
                    self.assertTrue(math.isfinite(float(sharpe_raw)), f"{sid}: non-finite annualized_sharpe")
                    if exit_days >= 2:
                        sharpe_present_count += 1

                sortino_raw = h5.get("annualized_sortino")
                if sortino_raw is not None:
                    self.assertTrue(math.isfinite(float(sortino_raw)), f"{sid}: non-finite annualized_sortino")
                    if exit_days >= 2:
                        sortino_present_count += 1

                pdia = entry["portfolio_diagnostics"]
                self.assertGreaterEqual(float(pdia["avg_daily_picks"]), 0.0)
                self.assertGreaterEqual(float(pdia["max_daily_picks"]), float(pdia["avg_daily_picks"]) - 1e-6)
                self.assertGreaterEqual(float(pdia["turnover_pct"]), 0.0)
                self.assertLessEqual(float(pdia["turnover_pct"]), 200.0)
                self.assertGreaterEqual(int(pdia["distinct_stocks"]), 1)

                self.assertIsInstance(entry["by_regime"], dict)
                self.assertIsInstance(entry["by_year"], dict)
                self.assertGreaterEqual(int(entry["positive_years"]), 0)
                self.assertLessEqual(int(entry["positive_years"]), int(entry["years_tested"]))

                proxy_share = entry["data_window"].get("proxy_share_pct")
                if proxy_share is not None:
                    self.assertTrue(0.0 <= float(proxy_share) <= 100.0)

            self.assertGreater(checked_ready, 0)
            self.assertGreater(
                sharpe_present_count,
                0,
                "Expected at least one ready strategy with exit_day_count>=2 to expose finite annualized_sharpe",
            )
            self.assertGreater(
                sortino_present_count,
                0,
                "Expected at least one ready strategy with exit_day_count>=2 to expose finite annualized_sortino",
            )

            # Short-window chip/inst screeners (55d chip / 65d inst vs 6.5y OHLCV) MUST disclose pit_caveats
            chip_screeners_with_caveats = [
                sid
                for sid in ("rising_storm", "high_risk", "key_branch", "etf_recommendations")
                if len(report["strategies"][sid]["data_window"]["pit_caveats"]) > 0
            ]
            self.assertGreaterEqual(
                len(chip_screeners_with_caveats),
                1,
                "Short-window chip/inst/ETF strategies must disclose horizon/proxy PIT caveats",
            )


if __name__ == "__main__":
    unittest.main()
