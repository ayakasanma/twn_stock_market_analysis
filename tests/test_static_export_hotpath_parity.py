from __future__ import annotations

from datetime import date, timedelta
import json
import unittest
import warnings

from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

import backend.models  # noqa: F401
from backend.database import Base
from backend.services.branch_classifier import (
    NATURE_ACCUMULATE,
    NATURE_FOREIGN,
    NATURE_NEXT_DAY,
    NATURE_RETAIL,
    NATURE_SWING,
    classify_branch_from_history,
)
from backend.services.db_migrations import ensure_valuation_tables, run_migrations
from backend.services.key_branch_analyzer import analyze_stock_key_branches
from backend.services.kline_read import get_kline_series
from backend.services.stock_analysis import stock_analysis_payload
from backend.services.supply_chain_intelligence import prepare_supply_chain_export_cache
from backend.services.valuation_engine import get_valuation, prepare_valuation_export_cache
from scripts.export_static_api import (
    build_taiwan_stock_export_bundle,
    prepare_taiwan_export_context,
)


def _make_memory_db() -> tuple[object, Session]:
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    run_migrations(engine)
    db = Session(engine)
    ensure_valuation_tables(db)
    return engine, db


def _weekday_dates(end: date, count: int) -> list[date]:
    out: list[date] = []
    cur = end
    while len(out) < count:
        if cur.weekday() < 5:
            out.append(cur)
        cur -= timedelta(days=1)
    out.reverse()
    return out


class StaticExportHotpathParityTests(unittest.TestCase):
    def test_shared_branch_nature_cache_eliminates_repeat_scans_and_preserves_pit_parity(self):
        engine, db = _make_memory_db()
        try:
            as_of = date(2026, 12, 31)
            days = _weekday_dates(as_of, 245)
            # Three stocks:
            # 2330 & 2317 share as_of=2026-12-31 and the same brokers.
            # 8358 is suspended earlier (as_of=days[-21]) to verify per-as_of bucket isolation:
            # broker '9200' acts as swing <= days[-21], then turns next-day after days[-21]!
            cutoff_8358 = days[-27]
            db.execute(
                text(
                    """
                    INSERT INTO stock_basic(stock_id, name, industry, type)
                    VALUES ('2330', '台積電', '半導體業', 'twse'),
                           ('2317', '鴻海', '其他電子業', 'twse'),
                           ('8358', '金居', '電子零組件業', 'tpex')
                    """
                )
            )
            for sid, end_slice in (("2330", days), ("2317", days), ("8358", days[:-26])):
                base = 100.0 if sid != "2330" else 800.0
                for idx, d in enumerate(end_slice):
                    px = base + idx * 0.2
                    db.execute(
                        text(
                            "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) "
                            "VALUES (:d, :sid, :o, :h, :l, :c, 5000)"
                        ),
                        {"d": d.isoformat(), "sid": sid, "o": px, "h": px + 1.0, "l": px - 1.0, "c": px + 0.5},
                    )

            # Seed daily_chip across last 32 days (leaving branch_point_nature intentionally empty!).
            chip_days = days[-32:]
            for idx, d in enumerate(chip_days):
                d_iso = d.isoformat()
                # Foreign broker 1440 (JPMorgan)
                for sid in ("2330", "2317", "8358"):
                    if sid == "8358" and d > cutoff_8358:
                        continue
                    db.execute(
                        text(
                            "INSERT INTO daily_chip(date, stock_id, securities_trader_id, securities_trader, price, buy, sell) "
                            "VALUES (:d, :sid, '1440', '摩根大通', 100.0, 200, 50)"
                        ),
                        {"d": d_iso, "sid": sid},
                    )
                # Accumulate broker 9800 (steady net buy across >20 dates)
                for sid in ("2330", "2317"):
                    db.execute(
                        text(
                            "INSERT INTO daily_chip(date, stock_id, securities_trader_id, securities_trader, price, buy, sell) "
                            "VALUES (:d, :sid, '9800', '元大總公司', 100.0, 300, 20)"
                        ),
                        {"d": d_iso, "sid": sid},
                    )
                # Broker 9200: 8 steady buy days <= cutoff_8358 (swing), then 20 alternating buy/sell days (next_day)!
                if d <= cutoff_8358:
                    for sid in ("2330", "2317", "8358"):
                        db.execute(
                            text(
                                "INSERT INTO daily_chip(date, stock_id, securities_trader_id, securities_trader, price, buy, sell) "
                                "VALUES (:d, :sid, '9200', '凱基台北', 100.0, 150, 50)"
                            ),
                            {"d": d_iso, "sid": sid},
                        )
                else:
                    b_v, s_v = (400, 0) if idx % 2 == 0 else (0, 400)
                    for sid in ("2330", "2317"):
                        db.execute(
                            text(
                                "INSERT INTO daily_chip(date, stock_id, securities_trader_id, securities_trader, price, buy, sell) "
                                "VALUES (:d, :sid, '9200', '凱基台北', 100.0, :b, :s)"
                            ),
                            {"d": d_iso, "sid": sid, "b": b_v, "s": s_v},
                        )
                # Retail small broker 5555 (avg vol < 50)
                for sid in ("2330", "2317"):
                    db.execute(
                        text(
                            "INSERT INTO daily_chip(date, stock_id, securities_trader_id, securities_trader, price, buy, sell) "
                            "VALUES (:d, :sid, '5555', '小散戶券商', 100.0, 10, 5)"
                        ),
                        {"d": d_iso, "sid": sid},
                    )
            # Sparse broker 7777 (< 10 rows -> None)
            for d in chip_days[-3:]:
                for sid in ("2330", "2317"):
                    db.execute(
                        text(
                            "INSERT INTO daily_chip(date, stock_id, securities_trader_id, securities_trader, price, buy, sell) "
                            "VALUES (:d, :sid, '7777', '少筆數分點', 100.0, 100, 20)"
                        ),
                        {"d": d.isoformat(), "sid": sid},
                    )
            db.commit()

            # Compute uncached live payloads as ground truth.
            live_payloads = {
                sid: stock_analysis_payload(db, sid)
                for sid in ("2330", "2317", "8358")
            }

            # Now run with prepare_taiwan_export_context and count broker-history SQL queries.
            sc_cache = prepare_supply_chain_export_cache(db)
            ctx = prepare_taiwan_export_context(db)
            broker_scan_queries: list[str] = []

            def _track_sql(conn, cursor, statement, parameters, context, executemany):
                if "FROM daily_chip" in statement and "securities_trader_id = " in statement:
                    broker_scan_queries.append(str(parameters))

            event.listen(engine, "before_cursor_execute", _track_sql)
            try:
                cached_payloads = {}
                for sid in ("2330", "2317", "8358"):
                    bars = get_kline_series(db, sid, limit=2880, tf="D", is_global=False, assume_schema_ready=True)
                    cached_payloads[sid] = stock_analysis_payload(
                        db,
                        sid,
                        bars=bars[-360:],
                        supply_chain_export_cache=sc_cache,
                        export_context=ctx,
                    )
            finally:
                event.remove(engine, "before_cursor_execute", _track_sql)

            # Strict 100% deep equality with uncached live payloads for every stock!
            for sid in ("2330", "2317", "8358"):
                self.assertEqual(cached_payloads[sid], live_payloads[sid], msg=f"mismatch for {sid}")

            # Verify per-as_of bucket isolation: two distinct as_of buckets exist!
            by_as_of = ctx["branch_nature_cache_by_as_of"]
            self.assertIn(as_of.isoformat(), by_as_of)
            self.assertIn(cutoff_8358.isoformat(), by_as_of)
            # On 2330/2317 (as_of=2026-12-31), the 4 domestic brokers (9800, 9200, 5555, 7777) were
            # scanned ONCE total across both stocks (4 queries), plus 1 domestic broker (9200) on 8358's older bucket = 5 total (NOT 9!).
            self.assertEqual(len(broker_scan_queries), 5)
            # Verify 9200 is classified differently across the two as_of buckets!
            self.assertEqual(by_as_of[cutoff_8358.isoformat()]["9200"], NATURE_SWING)
            self.assertEqual(by_as_of[as_of.isoformat()]["9200"], NATURE_NEXT_DAY)
            self.assertEqual(by_as_of[as_of.isoformat()]["9800"], NATURE_ACCUMULATE)
            self.assertEqual(by_as_of[as_of.isoformat()]["5555"], NATURE_RETAIL)
            self.assertEqual(by_as_of[as_of.isoformat()]["1440"], NATURE_FOREIGN)
            self.assertIsNone(by_as_of[as_of.isoformat()]["7777"])
        finally:
            db.close()
            engine.dispose()

    def test_analyze_stock_key_branches_prefetched_bars_and_ipo_fallback_parity(self):
        engine, db = _make_memory_db()
        try:
            as_of = date(2026, 12, 31)
            days = _weekday_dates(as_of, 240)
            db.execute(
                text("INSERT INTO stock_basic(stock_id, name, industry, type) VALUES ('2330', '台積電', '半導體業', 'twse')")
            )
            for idx, d in enumerate(days):
                px = 100.0 + idx * 0.5
                db.execute(
                    text(
                        "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) "
                        "VALUES (:d, '2330', :o, :h, :l, :c, 10000)"
                    ),
                    {"d": d.isoformat(), "o": px, "h": px + 2.0, "l": px - 2.0, "c": px + 1.0},
                )
            for idx, d in enumerate(days[-35:]):
                for b_i in range(28):
                    tid = f"{3000 + b_i}"
                    buy_v = 200 + b_i * 5 if (idx + b_i) % 3 != 0 else 10
                    sell_v = 20 if (idx + b_i) % 3 != 0 else 250 + b_i * 4
                    db.execute(
                        text(
                            "INSERT INTO daily_chip(date, stock_id, securities_trader_id, securities_trader, price, buy, sell) "
                            "VALUES (:d, '2330', :tid, :name, NULL, :b, :s)"
                        ),
                        {"d": d.isoformat(), "tid": tid, "name": f"分點{tid}", "b": buy_v, "s": sell_v},
                    )
            db.commit()

            ref = analyze_stock_key_branches(db, "2330", as_of=as_of, limit=5)
            bars = get_kline_series(db, "2330", limit=240, tf="D", is_global=False, assume_schema_ready=True)

            # 1) Full prefetched_bars (>= 180d) skips kline_technical & stock_basic queries and matches 100%.
            sql_hits: list[str] = []

            def _track(conn, cursor, statement, parameters, context, executemany):
                if "kline_technical" in statement or "stock_basic" in statement:
                    sql_hits.append(statement)

            event.listen(engine, "before_cursor_execute", _track)
            try:
                prefetched = analyze_stock_key_branches(
                    db,
                    "2330",
                    as_of=as_of,
                    limit=5,
                    prefetched_bars=bars,
                    prefetched_name="台積電",
                )
            finally:
                event.remove(engine, "before_cursor_execute", _track)

            self.assertEqual(prefetched, ref)
            self.assertEqual(sql_hits, [])
            # Verify every returned branch in branches/recent_buying/recent_selling has populated history.
            for section in ("branches", "recent_buying", "recent_selling"):
                for item in prefetched[section]:
                    self.assertTrue(len(item["history"]) > 0)

            # 2) Short prefetched_bars slice (< 180d) safely falls back to DB kline_technical and still matches 100%.
            short_res = analyze_stock_key_branches(
                db,
                "2330",
                as_of=as_of,
                limit=5,
                prefetched_bars=bars[-30:],
                prefetched_name="台積電",
            )
            self.assertEqual(short_res, ref)
        finally:
            db.close()
            engine.dispose()

    def test_classify_branch_from_history_overflow_and_corrupt_rows_safe(self):
        engine, db = _make_memory_db()
        try:
            as_of = date(2026, 4, 30)
            days = _weekday_dates(as_of, 15)
            # Insert huge values + corrupt date/numeric rows + out-of-order timestamps.
            for idx, d in enumerate(reversed(days)):
                db.execute(
                    text(
                        "INSERT INTO daily_chip(date, stock_id, securities_trader_id, securities_trader, price, buy, sell) "
                        "VALUES (:d, '2330', '8888', '極端測試分點', 100.0, :b, :s)"
                    ),
                    {"d": d.isoformat(), "b": 1e307 if idx % 2 == 0 else 1e307, "s": 0.0},
                )
            db.execute(
                text(
                    "INSERT INTO daily_chip(date, stock_id, securities_trader_id, securities_trader, price, buy, sell) "
                    "VALUES ('bad-date', '2330', '8888', '極端測試分點', 100.0, 100, 0), "
                    "('2026-04-01', '2330', '8888', '極端測試分點', 100.0, NULL, 10)"
                )
            )
            db.commit()
            with warnings.catch_warnings(record=True) as w_rec:
                warnings.simplefilter("always", RuntimeWarning)
                cls = classify_branch_from_history(db, "8888", lookback_days=90, persist=False, as_of=as_of)
            self.assertEqual(len(w_rec), 0)
            self.assertEqual(cls, NATURE_SWING)
        finally:
            db.close()
            engine.dispose()

    def test_valuation_export_cache_and_single_revenue_query_exact_parity(self):
        engine, db = _make_memory_db()
        try:
            primary_as_of = date(2026, 12, 31)
            older_as_of = date(2026, 11, 30)
            days = _weekday_dates(primary_as_of, 260)

            db.execute(
                text(
                    """
                    INSERT INTO stock_basic(stock_id, name, industry, type)
                    VALUES ('2330', '台積電', '半導體業', 'twse'),
                           ('2317', '鴻海', '電腦及週邊設備業', 'twse'),
                           ('8358', '金居', '電子零組件業', 'tpex')
                    """
                )
            )
            db.execute(
                text(
                    """
                    INSERT INTO stock_theme_cache(stock_id, name, industry, precise_group, hot_tags, updated_at)
                    VALUES ('2330', '台積電', '半導體業', '晶圓代工', '["AI","先進製程"]', '2026-12-31'),
                           ('2317', '鴻海', '電腦及週邊設備業', 'AI伺服器', '["GB200"]', '2026-12-31'),
                           ('8358', '金居', '電子零組件業', '銅箔基板', '["高頻高速"]', '2026-11-30')
                    """
                )
            )

            # 2317 has a 50% split jump mid-year to test split quarantine cache parity!
            for sid in ("2330", "2317", "8358"):
                px = 100.0
                for idx, d in enumerate(days):
                    if sid == "2317" and idx == 120:
                        px *= 0.5
                    db.execute(
                        text(
                            "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) "
                            "VALUES (:d, :sid, :p, :h, :l, :p, 5000)"
                        ),
                        {"d": d.isoformat(), "sid": sid, "p": px, "h": px + 1.0, "l": px - 1.0},
                    )
                    px += 0.1

            for sid, snap_as_of in (
                ("2330", primary_as_of.isoformat()),
                ("2317", primary_as_of.isoformat()),
                ("8358", older_as_of.isoformat()),
            ):
                db.execute(
                    text(
                        """
                        INSERT INTO valuation_snapshot(
                          stock_id, as_of, forecast_eps, forecast_method, forecast_confidence, ttm_eps,
                          annual_eps_est, current_close, tier, eps_grade, status, band_metric,
                          anchor_values_json, price_anchors_json,
                          price_b1, price_b2, price_b3, price_b4, price_b5,
                          pe_q1, pe_q2, pe_q3, pe_q4, pe_q5,
                          fair_price, upside_to_fair_pct, updated_at
                        ) VALUES (
                          :sid, :as_of, 10.0, 'ttm', 'high', 10.0,
                          10.0, 120.0, '合理', 'A', 'ok_own_pe', 'pe',
                          '[8,10,12,15,18,22]', '[80,100,120,150,180,220]',
                          100, 120, 150, 180, 220,
                          10, 12, 15, 18, 22,
                          150.0, 25.0, :as_of
                        )
                        """
                    ),
                    {"sid": sid, "as_of": snap_as_of},
                )
                db.execute(
                    text(
                        "INSERT INTO daily_market_valuation(date, stock_id, official_pe, pb_ratio, dividend_yield, source, updated_at) "
                        "VALUES (:d, :sid, 12.5, 2.4, 3.1, 'twse_openapi', :d)"
                    ),
                    {"d": snap_as_of, "sid": sid},
                )
                db.execute(
                    text(
                        "INSERT INTO stock_capital_snapshot(date, stock_id, issued_common_shares, diluted_shares, source_name, source_url, updated_at) "
                        "VALUES ('2026-10-01', :sid, 100000000, 100000000, 'mops', '', '2026-10-01')"
                    ),
                    {"sid": sid},
                )
                for y, q, qd, eps_v in (
                    (2025, 1, "2025-03-31", 2.0),
                    (2025, 2, "2025-06-30", 2.2),
                    (2025, 3, "2025-09-30", 2.4),
                    (2025, 4, "2025-12-31", 2.6),
                    (2026, 1, "2026-03-31", 2.5),
                    (2026, 2, "2026-06-30", 2.7),
                    (2026, 3, "2026-09-30", 2.9),
                ):
                    db.execute(
                        text(
                            "INSERT INTO quarterly_eps(date, stock_id, eps_basic, source, year, quarter) "
                            "VALUES (:d, :sid, :eps, 'finmind', :y, :q)"
                        ),
                        {"d": qd, "sid": sid, "eps": eps_v, "y": y, "q": q},
                    )
                for m in range(1, 12):
                    db.execute(
                        text(
                            "INSERT INTO monthly_revenue(date, stock_id, revenue, revenue_year, revenue_month, yoy_pct) "
                            "VALUES (:d, :sid, 5000000, 2026, :m, 15.0)"
                        ),
                        {"d": f"2026-{m:02d}-10", "sid": sid, "m": m},
                    )
                    db.execute(
                        text(
                            "INSERT INTO monthly_pe(ym, stock_id, close_avg, ttm_eps, pe) "
                            "VALUES (:ym, :sid, 120.0, 10.0, 12.0)"
                        ),
                        {"ym": f"2026-{m:02d}", "sid": sid},
                    )

            # Add approved consensus, convertible bond, and catalyst scenario for 2330
            for idx, inst in enumerate(("高盛", "摩根大通", "花旗")):
                db.execute(
                    text(
                        """
                        INSERT INTO forward_eps_estimate(
                          estimate_id, stock_id, target_year, eps, institution,
                          source_url, source_title, review_status, published_at, discovered_at, updated_at
                        ) VALUES (
                          :eid, '2330', 2027, :eps, :inst,
                          'https://example.com/report', 'Research Note', 'approved', '2026-12-15', '2026-12-15', '2026-12-15'
                        )
                        """
                    ),
                    {"eid": f"est-{idx}", "eps": 13.0 + idx * 0.5, "inst": inst},
                )
            db.execute(
                text(
                    """
                    INSERT INTO convertible_bond_snapshot(
                      date, bond_code, stock_id, short_name, outstanding_amount,
                      conversion_price, maturity_date, listing_status
                    ) VALUES ('2026-12-31', '23301', '2330', '台積一', 500000000, 100.0, '2029-12-31', 'listed')
                    """
                )
            )
            db.execute(
                text(
                    """
                    INSERT INTO catalyst_scenario(
                      scenario_id, stock_id, title, review_status, published_at, updated_at,
                      diluted_shares, asp, fx_rate, attribution_ratio, net_margin,
                      units_low, units_base, units_high
                    ) VALUES (
                      'cat-1', '2330', '2nm ramp', 'approved', '2026-12-10', '2026-12-10',
                      100000000, 1000, 32.0, 1.0, 0.4,
                      1000, 2000, 3000
                    )
                    """
                )
            )
            db.commit()

            # 1) Uncached single-stock query count: monthly_revenue should only be queried ONCE (deduplicated!).
            uncached_rev_queries = 0

            def _track_uncached(conn, cursor, statement, parameters, context, executemany):
                nonlocal uncached_rev_queries
                if "FROM monthly_revenue" in statement:
                    uncached_rev_queries += 1

            event.listen(engine, "before_cursor_execute", _track_uncached)
            try:
                ref_2330 = get_valuation(db, "2330", as_of=primary_as_of)
            finally:
                event.remove(engine, "before_cursor_execute", _track_uncached)
            self.assertEqual(uncached_rev_queries, 1)

            ref_2317 = get_valuation(db, "2317", as_of=primary_as_of)
            ref_8358 = get_valuation(db, "8358", as_of=older_as_of)

            # 2) Cached path: verify 100% parity AND zero PRAGMA/split-scan queries on primary-date stocks!
            vcache = prepare_valuation_export_cache(db)
            self.assertEqual(vcache["primary_as_of_iso"], primary_as_of.isoformat())

            pragma_hits = 0
            kline_hits = 0

            def _track_cached(conn, cursor, statement, parameters, context, executemany):
                nonlocal pragma_hits, kline_hits
                if "PRAGMA table_info" in statement:
                    pragma_hits += 1
                if "FROM kline_technical" in statement:
                    kline_hits += 1

            event.listen(engine, "before_cursor_execute", _track_cached)
            try:
                cached_2330 = get_valuation(db, "2330", as_of=primary_as_of, export_cache=vcache)
                cached_2317 = get_valuation(db, "2317", as_of=primary_as_of, export_cache=vcache)
            finally:
                event.remove(engine, "before_cursor_execute", _track_cached)

            self.assertEqual(pragma_hits, 0)
            self.assertEqual(kline_hits, 0)
            self.assertEqual(cached_2330, ref_2330)
            self.assertEqual(cached_2317, ref_2317)
            # Off-date stock (8358 with older_as_of) falls back cleanly and matches 100%.
            cached_8358 = get_valuation(db, "8358", as_of=older_as_of, export_cache=vcache)
            self.assertEqual(cached_8358, ref_8358)
            json.dumps([cached_2330, cached_2317, cached_8358], allow_nan=False)
        finally:
            db.close()
            engine.dispose()

    def test_stock_analysis_subphase_timings_and_bundle_reporting(self):
        engine, db = _make_memory_db()
        try:
            as_of = date(2026, 12, 31)
            days = _weekday_dates(as_of, 60)
            db.execute(
                text("INSERT INTO stock_basic(stock_id, name, industry, type) VALUES ('2330', '台積電', '半導體業', 'twse')")
            )
            for idx, d in enumerate(days):
                px = 100.0 + idx
                db.execute(
                    text(
                        "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) "
                        "VALUES (:d, '2330', :p, :h, :l, :p, 5000)"
                    ),
                    {"d": d.isoformat(), "p": px, "h": px + 1.0, "l": px - 1.0},
                )
            db.commit()

            ctx = prepare_taiwan_export_context(db)
            sc_cache = prepare_supply_chain_export_cache(db)
            timings: dict[str, float] = {}
            payload_timed = stock_analysis_payload(
                db, "2330", supply_chain_export_cache=sc_cache, export_context=ctx, timings_out=timings
            )
            payload_plain = stock_analysis_payload(
                db, "2330", supply_chain_export_cache=sc_cache, export_context=ctx
            )
            self.assertEqual(payload_timed, payload_plain)
            expected_keys = {"patterns", "chip", "key_branches", "institutional", "valuation", "other"}
            self.assertEqual(set(timings.keys()), expected_keys)
            for key in expected_keys:
                self.assertGreaterEqual(timings[key], 0.0)

            bundle = build_taiwan_stock_export_bundle(
                "2330",
                None,
                None,
                sc_cache,
                db_session=db,
                export_context=ctx,
            )
            self.assertIsNotNone(bundle["analysis"])
            self.assertEqual(set(bundle["analysis_subphases"].keys()), expected_keys)
        finally:
            db.close()
            engine.dispose()


if __name__ == "__main__":
    unittest.main()
