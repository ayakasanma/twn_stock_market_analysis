from __future__ import annotations

from datetime import date, timedelta
import json
import tempfile
import unittest
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from backend.database import Base
import backend.models  # noqa: F401
from backend.services.pattern_backtester import run_pattern_rank_backtest
from backend.services.pattern_catalog import (
    LOW_EDGE_REVERSAL_CANDLES,
    get_empirical_profile,
    get_empirical_scorecard,
)
from backend.services.pattern_detector import (
    _is_pattern_alive,
    detect_all_rule,
    detect_candlesticks,
    detect_double_top_bottom,
    detect_flag,
    detect_rectangle,
    detect_triangle,
    detect_wedge,
)
from backend.services.pattern_ranker import (
    _build_weighted_rankings,
    _score_pattern,
    _success_rate_weight,
    compute_pattern_rankings_pit,
    get_pattern_rankings,
)
from backend.services import strategy_regression


def _trading_days(start: date, count: int) -> list[date]:
    out: list[date] = []
    d = start
    while len(out) < count:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def _bar(idx: int, o: float, h: float, lo: float, c: float, vol: int = 1500, base: date = date(2025, 1, 2)) -> dict:
    d = _trading_days(base, idx + 1)[-1]
    return {
        "date": d.isoformat(),
        "open": round(float(o), 2),
        "high": round(float(h), 2),
        "low": round(float(lo), 2),
        "close": round(float(c), 2),
        "volume": int(vol),
    }


class PatternAccuracyOverhaulTests(unittest.TestCase):
    def test_empirical_catalog_scorecard_and_weights(self) -> None:
        sc = get_empirical_scorecard()
        self.assertIn("window", sc)
        self.assertIn("total_liquid_detections", sc)
        self.assertIn("items", sc)
        self.assertGreaterEqual(len(sc["items"]), 50)
        for row in sc["items"]:
            self.assertIn(row["empirical_tier"], ("proven", "conditional", "low_edge"))
            self.assertGreaterEqual(row["empirical_weight"], 0.15)
            self.assertLessEqual(row["empirical_weight"], 0.95)
            self.assertTrue(row["taiwan_note"])

        ihs = get_empirical_profile("inverse_head_and_shoulders", timeframe="D", direction="bullish")
        self.assertEqual(ihs["empirical_tier"], "proven")
        hammer = get_empirical_profile("hammer", timeframe="D", direction="bullish")
        self.assertEqual(hammer["empirical_tier"], "low_edge")
        self.assertGreater(ihs["empirical_weight"], hammer["empirical_weight"])

        # _success_rate_weight uses Taiwan empirical_weight when pattern_id present,
        # and keeps legacy regex fallback when pattern_id is absent.
        self.assertEqual(
            _success_rate_weight({"pattern_id": "inverse_head_and_shoulders", "direction": "bullish"}, timeframe="D"),
            round(ihs["empirical_weight"], 4),
        )
        self.assertEqual(_success_rate_weight({"success_rate": "72%"}), 0.72)

    def test_candlestick_freshness_atr_geometry_and_momentum_status(self) -> None:
        # 1) Stale hammer 8 bars ago MUST NOT be emitted by default (recent=3)
        bars: list[dict] = []
        for i in range(30):
            c = 120.0 - (i * 0.5)
            bars.append(_bar(i, c + 0.3, c + 0.5, c - 0.5, c, 1500))
        # Inject a clean bottom hammer at index 21 (age = 8 bars)
        bars[21] = _bar(21, 108.0, 108.3, 103.0, 108.2, 3000)
        pats = detect_candlesticks(bars)
        self.assertFalse(any(p["pattern_id"] == "hammer" for p in pats))

        # 2) Fresh bottom hammer where recent_high is barely above entry uses ATR fallback so target > entry > stop
        bars_low: list[dict] = []
        for i in range(25):
            # Very tight shallow drift 100.5 -> 100.0 so recent_high (~100.7) <= hammer high * 1.01
            c = 100.5 - i * 0.02
            bars_low.append(_bar(i, c + 0.05, c + 0.15, c - 0.15, c, 1500))
        bars_low.append(_bar(25, 99.75, 100.0, 97.0, 99.95, 3200))
        pats_h = detect_all_rule(bars_low, tf="D")
        hammers = [p for p in pats_h if p["pattern_id"] == "hammer"]
        self.assertEqual(len(hammers), 1)
        self.assertGreater(hammers[0]["target_price"], hammers[0]["entry_price"])
        self.assertLess(hammers[0]["stop_loss"], hammers[0]["entry_price"])
        self.assertEqual(hammers[0]["signal_status"], "reference_candle")
        self.assertFalse(hammers[0]["confirmed"])
        self.assertEqual(hammers[0]["age_bars"], 0)

        # 3) Three white soldiers carries confirmed_momentum + confirmed=True
        bars_tws: list[dict] = []
        for i in range(22):
            bars_tws.append(_bar(i, 99.5, 100.5, 99.0, 100.0, 1200))
        bars_tws.append(_bar(22, 100.0, 103.2, 99.8, 103.0, 1600))
        bars_tws.append(_bar(23, 102.0, 106.2, 101.8, 106.0, 2100))
        bars_tws.append(_bar(24, 105.0, 109.2, 104.8, 109.0, 2800))
        tws_list = [p for p in detect_all_rule(bars_tws, tf="D") if p["pattern_id"] == "three_white_soldiers"]
        self.assertEqual(len(tws_list), 1)
        self.assertTrue(tws_list[0]["confirmed"])
        self.assertEqual(tws_list[0]["signal_status"], "confirmed_momentum")
        self.assertEqual(tws_list[0]["empirical_tier"], "proven")

    def test_dead_and_stale_double_bottom_filtered_out(self) -> None:
        # Build a double bottom whose breakout happened 15 bars ago (stale for D max_break_age=10)
        closes = []
        for i in range(80):
            if i < 20:
                c = 120.0 - i * 1.0
            elif i < 30:
                c = 100.0 - (i - 19) * 1.2  # trough 88 at i=29
            elif i < 40:
                c = 88.0 + (i - 29) * 1.2  # neckline 100 at i=39
            elif i < 50:
                c = 100.0 - (i - 39) * 1.1  # trough 89 at i=49
            elif i < 64:
                c = 89.0 + (i - 49) * 0.7
            elif i == 64:
                c = 104.0  # breakout 15 bars before end (i=79)
            else:
                c = 105.0  # still between neckline and target, but stale!
            closes.append(c)
        bars_stale = [_bar(i, c * 0.995, c * 1.01, c * 0.99, c, 1500) for i, c in enumerate(closes)]
        self.assertEqual(
            [p for p in detect_double_top_bottom(bars_stale, max_break_age=10) if p["pattern_id"] == "double_bottom"],
            [],
        )

        # Already hit target on breakout day -> dead pattern must be rejected
        bars_done = [_bar(i, c * 0.995, c * 1.01, c * 0.99, c, 1500) for i, c in enumerate(closes[:65])]
        bars_done[-1]["close"] = 135.0
        bars_done[-1]["high"] = 136.0
        self.assertEqual(
            [p for p in detect_double_top_bottom(bars_done, max_break_age=10) if p["pattern_id"] == "double_bottom"],
            [],
        )

    def test_unbroken_triangle_wedge_rectangle_never_get_volume_confirmed_true(self) -> None:
        # Clean unbroken falling wedge with shrinking volume -> volume_confirmed MUST be False!
        fw_bars = []
        for i in range(50):
            phase = i % 6
            top = 130.0 - i * 0.65
            bot = 105.0 - i * 0.25
            vol = 3000 if i < 25 else 800  # strongly shrinking volume
            if phase == 2:
                h, lo, c = top, bot + 2.0, top - 0.5
            elif phase == 5:
                h, lo, c = top - 2.0, bot, bot + 0.5
            else:
                mid = (top + bot) / 2.0
                h, lo, c = mid + 0.5, mid - 0.5, mid
            fw_bars.append(_bar(i, c, h, lo, c, vol))
        wedges = detect_wedge(fw_bars, window=40)
        self.assertEqual(len(wedges), 1)
        self.assertFalse(wedges[0]["confirmed"])
        self.assertFalse(wedges[0]["volume_confirmed"])

        # Clean unbroken rectangle with >=3.5% height -> volume_confirmed MUST be False!
        rect_bars = []
        for i in range(50):
            phase = i % 6
            if phase == 2:
                h, lo, c = 110.0, 104.0, 108.5
            elif phase == 5:
                h, lo, c = 106.0, 100.0, 101.5
            else:
                h, lo, c = 106.0, 103.5, 105.0
            rect_bars.append(_bar(i, c, h, lo, c, 2000 if i < 25 else 900))
        rects = detect_rectangle(rect_bars, window=40)
        self.assertEqual(len(rects), 1)
        self.assertFalse(rects[0]["confirmed"])
        self.assertFalse(rects[0]["volume_confirmed"])

        # Tiny 1% noise rectangle MUST be rejected (<3.5% minimum box height)
        tiny_rect = []
        for i in range(50):
            phase = i % 6
            if phase == 2:
                h, lo, c = 101.0, 100.2, 100.8
            elif phase == 5:
                h, lo, c = 100.6, 100.0, 100.2
            else:
                h, lo, c = 100.6, 100.3, 100.5
            tiny_rect.append(_bar(i, c, h, lo, c, 1500))
        self.assertEqual(detect_rectangle(tiny_rect, window=40), [])

        # Clean unbroken ascending triangle with shrinking volume -> volume_confirmed MUST be False!
        tri_bars = []
        for i in range(50):
            phase = i % 6
            top = 120.0
            bot = 100.0 + i * 0.30
            if phase == 2:
                h, lo, c = top, bot + 1.0, top - 0.5
            elif phase == 5:
                h, lo, c = top - 1.0, bot, bot + 0.5
            else:
                mid = (top + bot) / 2.0
                h, lo, c = mid + 0.4, mid - 0.4, mid
            tri_bars.append(_bar(i, c, h, lo, c, 3000 if i < 25 else 900))
        tris = detect_triangle(tri_bars, window=40)
        self.assertEqual(len(tris), 1)
        self.assertEqual(tris[0]["pattern_id"], "ascending_triangle")
        self.assertFalse(tris[0]["confirmed"])
        self.assertFalse(tris[0]["volume_confirmed"])

    def test_flag_detects_confirmed_breakout_and_buffers_stop_loss(self) -> None:
        # 15 flat base bars + 8-bar pole (+20% rally) + 5-bar tight flag + 1 breakout bar
        bars: list[dict] = []
        for i in range(15):
            bars.append(_bar(i, 99.5, 100.5, 99.0, 100.0, 1000))
        # Pole: i=15..22, 100 -> 122
        for k in range(8):
            c = 100.0 + (k + 1) * 2.75
            bars.append(_bar(15 + k, c - 1.0, c + 1.2, c - 1.5, c, 2800))
        # Flag consolidation: i=23..27, narrow range 119..121.5 on shrinking volume
        flag_low_raw = 118.8
        flag_high_raw = 121.5
        for k in range(5):
            c = 120.5 - k * 0.25
            bars.append(_bar(23 + k, c + 0.3, flag_high_raw - 0.2 * (k % 2), flag_low_raw + 0.2 * (k % 2), c, 700))
        # Breakout bar: i=28, closes decisively above flag_high_raw on strong volume
        bars.append(_bar(28, 121.0, 124.2, 120.8, 123.5, 3200))

        flags = detect_flag(bars)
        bulls = [p for p in flags if p["pattern_id"] == "bull_flag"]
        self.assertEqual(len(bulls), 1)
        bf = bulls[0]
        self.assertTrue(bf["confirmed"])
        self.assertEqual(bf["signal_status"], "confirmed_breakout")
        # ATR-buffered stop MUST sit strictly below raw flag low (prevents 85% washout stop-outs)
        self.assertLess(bf["stop_loss"], flag_low_raw)
        self.assertGreater(bf["target_price"], bf["entry_price"])
        self.assertTrue(_is_pattern_alive("bullish", 123.5, bf["entry_price"], bf["target_price"], bf["stop_loss"], confirmed=True))

    def test_scoring_and_weighted_rankings_exclude_low_edge_and_countertrend_forming(self) -> None:
        proven_ct = {
            "pattern_id": "inverse_head_and_shoulders",
            "direction": "bullish",
            "confidence": 0.78,
            "confirmed": True,
            "signal_status": "confirmed_breakout",
            "trend_aligned": True,
            "volume_confirmed": True,
            "age_bars": 0,
            "empirical_tier": "proven",
            "source": "rule",
        }
        forming_counter = {
            "pattern_id": "double_bottom",
            "direction": "bullish",
            "confidence": 0.78,
            "confirmed": False,
            "signal_status": "forming",
            "trend_aligned": False,
            "volume_confirmed": False,
            "age_bars": 5,
            "empirical_tier": "conditional",
            "source": "rule",
        }
        low_edge_candle = {
            "pattern_id": "hammer",
            "direction": "bullish",
            "confidence": 0.78,
            "confirmed": False,
            "signal_status": "reference_candle",
            "trend_aligned": False,
            "volume_confirmed": True,
            "age_bars": 0,
            "empirical_tier": "low_edge",
            "source": "rule",
        }
        self.assertGreater(_score_pattern(proven_ct), _score_pattern(forming_counter))
        self.assertGreater(_score_pattern(forming_counter), _score_pattern(low_edge_candle))

        rows = [
            {
                "timeframe": "D",
                "direction": "bullish",
                "pattern_id": "hammer",
                "rank_no": 1,
                "stock_id": "1101",
                "name": "台泥",
                "confidence": 0.80,
                "score": _score_pattern(low_edge_candle),
                "volume": 5000,
                "pattern": low_edge_candle,
            },
            {
                "timeframe": "D",
                "direction": "bullish",
                "pattern_id": "double_bottom",
                "rank_no": 1,
                "stock_id": "1102",
                "name": "亞泥",
                "confidence": 0.78,
                "score": _score_pattern(forming_counter),
                "volume": 5000,
                "pattern": forming_counter,
            },
            {
                "timeframe": "D",
                "direction": "bullish",
                "pattern_id": "inverse_head_and_shoulders",
                "rank_no": 1,
                "stock_id": "2330",
                "name": "台積電",
                "confidence": 0.78,
                "score": _score_pattern(proven_ct),
                "volume": 20000,
                "pattern": proven_ct,
            },
        ]
        weighted = _build_weighted_rankings(rows, top_n=20)
        d_bull = [s for s in weighted if s["timeframe"] == "D" and s["direction"] == "bullish"][0]
        sids = [item["stock_id"] for item in d_bull["items"]]
        self.assertEqual(sids, ["2330"])
        self.assertNotIn("1101", sids)
        self.assertNotIn("1102", sids)
        self.assertIn("hammer", LOW_EDGE_REVERSAL_CANDLES)

    def test_cache_pit_and_fast_regression_bit_for_bit_parity_with_empirical_fields(self) -> None:
        days = _trading_days(date(2025, 1, 2), 65)
        as_of = days[-1]
        closes = []
        for i in range(65):
            if i < 20:
                c = 120.0 - i * 0.9
            elif i < 30:
                c = 102.0 - (i - 19) * 1.4
            elif i < 40:
                c = 88.0 + (i - 29) * 1.2
            elif i < 50:
                c = 100.0 - (i - 39) * 1.1
            elif i < 64:
                c = 89.0 + (i - 49) * (10.0 / 15.0)
            else:
                c = 104.0
            closes.append(round(c, 2))
        bars = [
            {
                "date": d.isoformat(),
                "open": round(c * 0.992, 2),
                "high": round(c * 1.015, 2),
                "low": round(c * 0.985, 2),
                "close": c,
                "volume": 4500 if idx == 64 else 1500,
            }
            for idx, (d, c) in enumerate(zip(days, closes))
        ]

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "parity.db"
            engine = create_engine(f"sqlite+pysqlite:///{db_path}")
            Base.metadata.create_all(engine)
            with engine.begin() as conn:
                conn.execute(text("INSERT INTO stock_basic(stock_id, name, industry) VALUES ('2330', '台積電', '半導體')"))
                for b in bars:
                    conn.execute(
                        text(
                            "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) "
                            "VALUES (:date, '2330', :open, :high, :low, :close, :volume)"
                        ),
                        b,
                    )
            with Session(engine) as db:
                live = get_pattern_rankings(db, force=True, top_n=20, min_volume=0.0)
                live_cached = get_pattern_rankings(db, force=False, top_n=20, min_volume=0.0)
                self.assertFalse(live_cached["rebuilt"])
                # Simulate legacy pre-v2 cache row (version = NULL) -> must auto-rebuild on force=False!
                db.execute(text("UPDATE pattern_rank_cache_meta SET version = NULL"))
                db.commit()
                live_rebuilt = get_pattern_rankings(db, force=False, top_n=20, min_volume=0.0)
                self.assertTrue(live_rebuilt["rebuilt"])
                pit = compute_pattern_rankings_pit(db, as_of, top_n=20, min_volume=0.0)
                fast = strategy_regression._compute_pattern_rankings_pit_fast(
                    as_of,
                    [("2330", "台積電", bars, [])],
                    top_n=20,
                    min_volume=0.0,
                )
            engine.dispose()

            self.assertEqual(live["sections"], pit["sections"])
            self.assertEqual(live["weighted_rankings"], pit["weighted_rankings"])
            self.assertEqual(live["empirical_scorecard"], pit["empirical_scorecard"])
            self.assertEqual(live_rebuilt["sections"], pit["sections"])
            self.assertEqual(pit["sections"], fast["sections"])
            self.assertEqual(pit["weighted_rankings"], fast["weighted_rankings"])
            self.assertEqual(pit["stock_summary"], fast["stock_summary"])
            self.assertGreater(len(live["sections"]), 0)
            first_sec = live["sections"][0]
            self.assertIn("empirical_tier", first_sec)
            self.assertIn("taiwan_stats", first_sec)
            self.assertIn("confirmed", first_sec["items"][0])
            self.assertIn("trend_aligned", first_sec["items"][0])

    def test_backtester_market_excess_alpha_target_stop_and_confirmed_only(self) -> None:
        days = _trading_days(date(2026, 7, 1), 6)
        as_of = days[1]
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "bt_v2.db"
            engine = create_engine(f"sqlite+pysqlite:///{db_path}")
            Base.metadata.create_all(engine)
            with engine.begin() as conn:
                conn.execute(
                    text(
                        """
                        CREATE TABLE pattern_rank_history (
                          as_of TEXT NOT NULL, timeframe TEXT NOT NULL, direction TEXT NOT NULL,
                          pattern_id TEXT NOT NULL, rank_no INTEGER NOT NULL, stock_id TEXT NOT NULL,
                          name TEXT, confidence REAL, score REAL, last_anchor_date TEXT,
                          close_price REAL, volume REAL, entry_price REAL, target_price REAL,
                          stop_loss REAL, volume_ratio REAL, volume_confirmed INTEGER,
                          source TEXT, pattern_json TEXT, computed_at TEXT,
                          PRIMARY KEY (as_of, timeframe, direction, pattern_id, rank_no)
                        )
                        """
                    )
                )
                # 6 liquid stocks so market benchmark (>=5 stocks) is active:
                # 2330 (bullish confirmed, hits target_first: +10% vs market ~+2% -> excess ~+8%)
                # 2331 (bullish forming, hits stop_first: -6%, same-bar stop beats target!)
                # 2332..2335 (market benchmark peers: +2% flat)
                series = {
                    "2330": [
                        (days[0], 99, 100, 98, 99.5),
                        (days[1], 99.5, 101, 99, 100),
                        (days[2], 100, 111, 99, 108),  # hits target 110 without touching stop 95
                        (days[3], 108, 112, 107, 110),
                    ],
                    "2331": [
                        (days[0], 99, 100, 98, 99.5),
                        (days[1], 99.5, 101, 99, 100),
                        (days[2], 100, 112, 94, 95),  # touches BOTH stop 95 and target 110 -> conservative stop_first!
                        (days[3], 95, 96, 93, 94),
                    ],
                }
                for sid in ("2332", "2333", "2334", "2335"):
                    series[sid] = [
                        (days[0], 100, 101, 99, 100),
                        (days[1], 100, 101, 99, 100),
                        (days[2], 100, 102, 99.5, 101),
                        (days[3], 101, 103, 100.5, 102),  # +2% O2C
                    ]
                for sid, rows in series.items():
                    for d, o, h, lo, c in rows:
                        conn.execute(
                            text(
                                "INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume) "
                                "VALUES (:d,:s,:o,:h,:l,:c,2000)"
                            ),
                            {"d": d.isoformat(), "s": sid, "o": o, "h": h, "l": lo, "c": c},
                        )

                conn.execute(
                    text(
                        """
                        INSERT INTO pattern_rank_history(
                          as_of, timeframe, direction, pattern_id, rank_no, stock_id, name,
                          confidence, score, last_anchor_date, close_price, volume,
                          entry_price, target_price, stop_loss, pattern_json, computed_at
                        ) VALUES
                          (:d, 'D', 'bullish', 'double_bottom', 1, '2330', '台積電', 0.85, 0.90, :d, 100, 2000, 100, 110, 95, :pj1, '2026-07-02'),
                          (:d, 'D', 'bullish', 'double_bottom', 2, '2331', '測試股', 0.70, 0.72, :d, 100, 2000, 100, 110, 95, :pj2, '2026-07-02')
                        """
                    ),
                    {
                        "d": as_of.isoformat(),
                        "pj1": json.dumps({"confirmed": True, "signal_status": "confirmed_breakout", "trend_aligned": True}),
                        "pj2": json.dumps({"confirmed": False, "signal_status": "forming", "trend_aligned": False}),
                    },
                )

            with Session(engine) as db:
                res_all = run_pattern_rank_backtest(db, hold_days=2, apply_costs=False, persist=False)
                res_conf = run_pattern_rank_backtest(db, hold_days=2, apply_costs=False, confirmed_only=True, persist=False)
            engine.dispose()

            # All: 2 trades -> 1 target_first (2330), 1 stop_first (2331 conservative tie-break)
            self.assertEqual(res_all["summary"]["trade_count"], 2)
            self.assertEqual(res_all["summary"]["target_stop_evaluable_count"], 2)
            self.assertAlmostEqual(res_all["summary"]["target_first_rate"], 0.5, places=4)
            self.assertAlmostEqual(res_all["summary"]["stop_first_rate"], 0.5, places=4)
            self.assertIsNotNone(res_all["summary"]["avg_excess_return_pct"])
            self.assertEqual(res_all["status_summaries"]["confirmed"]["trade_count"], 1)
            self.assertEqual(res_all["status_summaries"]["forming"]["trade_count"], 1)

            # Confirmed-only: keeps only 2330 -> 100% target_first, positive market excess alpha (~+8%)
            self.assertEqual(res_conf["summary"]["trade_count"], 1)
            self.assertAlmostEqual(res_conf["summary"]["target_first_rate"], 1.0, places=4)
            self.assertAlmostEqual(res_conf["summary"]["stop_first_rate"], 0.0, places=4)
            self.assertGreater(res_conf["summary"]["avg_excess_return_pct"], 5.0)
            self.assertAlmostEqual(res_conf["summary"]["excess_win_rate"], 1.0, places=4)


if __name__ == "__main__":
    unittest.main()
