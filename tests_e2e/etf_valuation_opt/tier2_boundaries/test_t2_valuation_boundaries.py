"""Tier 2 Boundary & Corner Cases — Valuation Domain (V-ACC-01..V-ACC-08).

Covers every sharp mathematical, statutory, governance, split-quarantine, peer-threshold,
precision, sanitization, and fail-soft boundary in the valuation engine & API.
"""
from __future__ import annotations

import math
import tempfile
import unittest
from datetime import date
from pathlib import Path
from typing import Any
from unittest.mock import patch

from sqlalchemy import text

from tests_e2e.etf_valuation_opt.helpers.synthetic_db import (
    VALUATION_AS_OF,
    build_valuation_universe_db,
    initialize_db_file,
    open_db_session,
    patch_taipei_today,
)
from tests_e2e.helpers.contracts import asgi_request_json, assert_all_finite


class TestT2ValuationBoundaries(unittest.TestCase):
    """Boundary and negative test cases for Valuation core services and FastAPI endpoints."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="t2_val_bnd_")
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / "val_bnd.db"
        self.meta = build_valuation_universe_db(self.db_path, as_of=VALUATION_AS_OF)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # 1. Partial <4Q EPS (1Q, 2Q, 3Q) -> ttm is None & zero non-null monthly_pe rows
    def test_partial_quarters_1q_2q_3q_yield_none_ttm_and_zero_monthly_pe(self) -> None:
        from backend.services.valuation_engine import build_monthly_pe, estimate_eps

        with open_db_session(self.db_path) as db:
            build_monthly_pe(db, years=5, as_of=VALUATION_AS_OF)
            for sid in ("7001", "7002", "7003"):
                est = estimate_eps(db, sid, as_of=VALUATION_AS_OF)
                self.assertIsNone(est["ttm"], f"{sid} (<4Q) must yield ttm=None")
                cnt = int(
                    db.execute(
                        text("SELECT COUNT(*) FROM monthly_pe WHERE stock_id=:s AND pe IS NOT NULL"),
                        {"s": sid},
                    ).scalar()
                    or 0
                )
                self.assertEqual(cnt, 0, f"{sid} (<4Q) must yield 0 non-null monthly_pe rows")

    # 2. Gap-quarter (missing 2025Q3) -> ttm is None & zero non-null monthly_pe rows
    def test_gap_quarter_missing_middle_quarter_rejected(self) -> None:
        from backend.services.valuation_engine import build_monthly_pe, estimate_eps

        with open_db_session(self.db_path) as db:
            build_monthly_pe(db, years=5, as_of=VALUATION_AS_OF)
            est = estimate_eps(db, "7004", as_of=VALUATION_AS_OF)
            cnt = int(
                db.execute(text("SELECT COUNT(*) FROM monthly_pe WHERE stock_id='7004' AND pe IS NOT NULL")).scalar() or 0
            )
        self.assertIsNone(est["ttm"], "7004 with missing 2025Q3 gap must return ttm=None")
        self.assertEqual(cnt, 0, "7004 with gap quarter must produce 0 non-null monthly_pe rows")

    # 3. Stale 2023 EPS -> rejected at 2026-07-15
    def test_stale_2023_eps_rejected_as_2026_ttm(self) -> None:
        from backend.services.valuation_engine import estimate_eps

        with open_db_session(self.db_path) as db:
            est = estimate_eps(db, "7005", as_of=VALUATION_AS_OF)
        self.assertIsNone(est["ttm"], "7005 stale 2023 EPS must not be accepted as current 2026 TTM")

    # 4. 8Q constant-15x inflation trap (7006) -> zero PE > 15.01, not ok_own_pe, not 特價
    def test_8q_constant_15x_inflation_trap_never_falsely_cheap(self) -> None:
        from backend.services.valuation_engine import (
            build_monthly_pe,
            get_valuation,
            rebuild_valuation_snapshot,
        )

        with open_db_session(self.db_path) as db:
            build_monthly_pe(db, years=5, as_of=VALUATION_AS_OF)
            rebuild_valuation_snapshot(db, as_of=VALUATION_AS_OF)
            inflated = db.execute(
                text("SELECT ym, pe FROM monthly_pe WHERE stock_id='7006' AND pe > 15.01")
            ).fetchall()
            val = get_valuation(db, "7006", as_of=VALUATION_AS_OF)

        self.assertEqual(inflated, [], f"7006 must have 0 inflated PE months > 15.01, got {inflated}")
        self.assertNotEqual(val["snapshot"]["status"], "ok_own_pe")
        self.assertNotEqual(val["snapshot"]["tier"], "特價")

    # 5. Negative EPS P/S fallback (3363): pe_q1..pe_q5 == None, current_pe == None, current_ps == 5.0
    def test_negative_eps_peer_ps_nulls_pe_fields_and_emits_current_ps(self) -> None:
        from backend.services.valuation_engine import (
            build_monthly_pe,
            get_valuation,
            list_valuations,
            rebuild_valuation_snapshot,
        )

        with open_db_session(self.db_path) as db:
            build_monthly_pe(db, years=5, as_of=VALUATION_AS_OF)
            rebuild_valuation_snapshot(db, as_of=VALUATION_AS_OF)
            det = get_valuation(db, "3363", as_of=VALUATION_AS_OF)
            row = list_valuations(db, stock_ids="3363", limit=5)[0]

        self.assertEqual(row["status"], "ok_peer_ps")
        self.assertEqual(row["band_metric"], "ps")
        for k in ("pe_q1", "pe_q2", "pe_q3", "pe_q4", "pe_q5"):
            self.assertIsNone(row[k])
        self.assertIsNone(row["current_pe"])
        self.assertIsNone(det["snapshot"].get("current_pe"))
        self.assertAlmostEqual(float(row.get("current_ps") or 0.0), 5.0, places=2)

    # 6. Loss-making improving-loss (-0.30 -> -0.10) -> forecast_signal_count == 0
    def test_loss_making_improving_loss_zero_positive_signals(self) -> None:
        from backend.services.valuation_engine import estimate_eps

        with open_db_session(self.db_path) as db:
            est = estimate_eps(db, "7103", as_of=VALUATION_AS_OF)

        self.assertEqual(
            est["forecast_signal_count"],
            0,
            f"V-ACC-03: Loss-making 7103 (latest_eps=-0.10 <= 0) must not accumulate positive acceleration signals, got {est['forecast_signal_count']}",
        )

    # 7. Sub-NT$10 low-price (7501) vs degenerate tiny-EPS (7502) valid_price_anchors guard
    def test_low_price_sub_10_valid_vs_degenerate_tiny_eps_rejected(self) -> None:
        from backend.services.valuation_engine import (
            build_monthly_pe,
            get_valuation,
            rebuild_valuation_snapshot,
            valid_price_anchors,
        )

        with open_db_session(self.db_path) as db:
            build_monthly_pe(db, years=5, as_of=VALUATION_AS_OF)
            rebuild_valuation_snapshot(db, as_of=VALUATION_AS_OF)
            v_7501 = get_valuation(db, "7501", as_of=VALUATION_AS_OF)
            v_7502 = get_valuation(db, "7502", as_of=VALUATION_AS_OF)

        # 7501 (<NT$10) has genuine sub-NT$1 strictly ascending price anchors
        s7501 = v_7501["snapshot"]
        self.assertEqual(s7501["status"], "ok_own_pe")
        b7501 = [s7501[f"price_b{i}"] for i in range(1, 6)]
        self.assertTrue(all(b is not None for b in b7501))
        self.assertTrue(all(b7501[i] < b7501[i + 1] for i in range(4)))
        self.assertLess(b7501[1] - b7501[0], 1.0, "7501 tier spans are < NT$1 and must remain strictly distinct")

        # 7502 (ttm=0.0005 -> rounded bounds collapse to 0.01) MUST clear bounds & reject degenerate scenario_valuations!
        s7502 = v_7502["snapshot"]
        self.assertNotIn(s7502["status"], ("ok_own_pe", "ok_peer_pe"), "7502 degenerate anchors must not produce ok_*_pe")
        self.assertIsNone(s7502["price_b1"])
        for scen in v_7502.get("scenario_valuations") or []:
            anc = scen.get("price_anchors")
            if anc is not None:
                self.assertTrue(
                    valid_price_anchors(anc),
                    f"V-ACC-06: scenario_valuations must enforce valid_price_anchors(); saw degenerate {anc}",
                )

    # 8. >35% raw K-line split jump (7405 & 7407) quarantines pre-split monthly_pe
    def test_split_jump_over_35_pct_quarantines_pre_split_months(self) -> None:
        from backend.services.valuation_engine import (
            build_monthly_pe,
            get_valuation,
            rebuild_valuation_snapshot,
        )

        with open_db_session(self.db_path) as db:
            build_monthly_pe(db, years=5, as_of=VALUATION_AS_OF)
            rebuild_valuation_snapshot(db, as_of=VALUATION_AS_OF)
            v_7405 = get_valuation(db, "7405", as_of=VALUATION_AS_OF)
            v_7407 = get_valuation(db, "7407", as_of=VALUATION_AS_OF)

        # 7405 split happened 2024-06 (25 clean months >= 20) -> anchors around 10x, NOT 20x!
        self.assertEqual(v_7405["snapshot"]["status"], "ok_own_pe")
        self.assertLess(float(v_7405["snapshot"]["pe_q5"]), 15.0, "7405 pre-split 20x months must be quarantined")

        # 7407 split happened 2025-05 (14 clean months < 20) -> must NOT stay ok_own_pe!
        self.assertNotEqual(v_7407["snapshot"]["status"], "ok_own_pe")
        self.assertIn("split_discontinuity_quarantined", v_7407["snapshot"].get("quality_flags") or [])

    # 9. Leave-one-out exact threshold (7 peers vs 8 peers) AND >60 peers (tail_limit=None proof)
    def test_leave_one_out_7_vs_8_peers_and_over_60_peers_no_truncation(self) -> None:
        from backend.services.valuation_engine import (
            build_monthly_pe,
            get_valuation,
            rebuild_valuation_snapshot,
            robust_six_anchors,
        )

        with open_db_session(self.db_path) as db:
            build_monthly_pe(db, years=5, as_of=VALUATION_AS_OF)
            rebuild_valuation_snapshot(db, as_of=VALUATION_AS_OF)
            v_7202 = get_valuation(db, "7202", as_of=VALUATION_AS_OF)
            v_7203 = get_valuation(db, "7203", as_of=VALUATION_AS_OF)
            v_7201 = get_valuation(db, "7201", as_of=VALUATION_AS_OF)

        # 7202 has 7 other peers (8 total with self -> 7 after leave-one-out < MIN_PRECISE_PEERS=8!)
        self.assertNotEqual(
            v_7202["snapshot"]["band_source"],
            "precise_group",
            f"V-ACC-04 leave-one-out: 7202 with only 7 other peers must NOT use precise_group (got {v_7202['snapshot']['band_source']}, peer_count={v_7202['snapshot']['peer_count']})",
        )
        # 7203 has 8 other peers (9 total with self -> exact 8 after leave-one-out == MIN_PRECISE_PEERS!)
        self.assertEqual(v_7203["snapshot"]["status"], "ok_peer_pe")
        self.assertEqual(v_7203["snapshot"]["band_source"], "precise_group")
        self.assertEqual(v_7203["snapshot"]["peer_count"], 8)

        # 7201 has >= 65 peers in 半導體業 -> tail_limit=None includes the 5 low peers (8..10x), NOT truncated to last 60!
        # Verify anchor[0] is strictly lower than a 60-tail-truncated computation of peer_pes_65
        truncated_anc = robust_six_anchors(self.meta["peer_pes_65"], min_samples=12, tail_limit=60)
        self.assertIsNotNone(truncated_anc)
        actual_anc = v_7201["primary_valuation"].get("metric_anchors") or v_7201["primary_valuation"].get("anchor_values")
        self.assertIsNotNone(actual_anc)
        self.assertLess(
            float(actual_anc[0]),
            float(truncated_anc[0]) - 0.5,
            f"V-ACC-04 >60 peers: peer pool must pass tail_limit=None (actual anchor[0]={actual_anc[0]} vs truncated={truncated_anc[0]})",
        )

        # Leave-one-out value invariance: mutating 7203's own price from 15x -> 195x (<200) MUST NOT shift its own peer anchors!
        anc_7203_15x = (
            v_7203["primary_valuation"].get("metric_anchors")
            or v_7203["primary_valuation"].get("anchor_values")
        )
        self.assertIsNotNone(anc_7203_15x, "V-ACC-04: 7203 @15x must expose metric_anchors")
        with open_db_session(self.db_path) as db:
            db.execute(
                text(
                    "UPDATE kline_technical "
                    "SET open = 1560.0, high = 1560.0, low = 1560.0, close = 1560.0 "
                    "WHERE stock_id = '7203'"
                )
            )
            db.commit()
            build_monthly_pe(db, years=5, as_of=VALUATION_AS_OF)
            rebuild_valuation_snapshot(db, as_of=VALUATION_AS_OF)
            v_7203_195x = get_valuation(db, "7203", as_of=VALUATION_AS_OF)

        self.assertEqual(v_7203_195x["snapshot"]["status"], "ok_peer_pe")
        self.assertEqual(v_7203_195x["snapshot"]["band_source"], "precise_group")
        self.assertEqual(v_7203_195x["snapshot"]["peer_count"], 8)
        anc_7203_195x = (
            v_7203_195x["primary_valuation"].get("metric_anchors")
            or v_7203_195x["primary_valuation"].get("anchor_values")
        )
        self.assertEqual(
            anc_7203_195x,
            anc_7203_15x,
            f"V-ACC-04 leave-one-out invariance violated: 7203 @195x {anc_7203_195x} != @15x {anc_7203_15x}",
        )

    # 10. FastAPI query validation (HTTP 422 on nan/inf/offset overflow, HTTP 400 on invalid source)
    def test_api_rejects_nan_inf_offset_overflow_and_invalid_eps_source(self) -> None:
        import backend.main as main_mod

        with open_db_session(self.db_path) as db:
            def _override_db():
                yield db

            main_mod.app.dependency_overrides[main_mod.get_db] = _override_db
            try:
                st_nan, _ = asgi_request_json(main_mod.app, "GET", "/api/valuation", query_string="min_eps=nan")
                st_inf, _ = asgi_request_json(main_mod.app, "GET", "/api/valuation", query_string="min_eps=inf")
                st_off, _ = asgi_request_json(main_mod.app, "GET", "/api/valuation", query_string="offset=999999999999999999")
                st_src, _ = asgi_request_json(main_mod.app, "POST", "/api/data/load-real-eps", query_string="source=invalid&background=false")
            finally:
                main_mod.app.dependency_overrides.clear()

        self.assertEqual(st_nan, 422)
        self.assertEqual(st_inf, 422)
        self.assertEqual(st_off, 422)
        self.assertEqual(st_src, 400)

    # 11. Non-contiguous 12M revenue (7301) & newest-month NULL YoY + unfiled month (7302)
    def test_non_contiguous_revenue_rejected_and_null_yoy_filtered_before_limit_3(self) -> None:
        from backend.services.valuation_engine import (
            build_monthly_pe,
            estimate_eps,
            get_valuation,
            rebuild_valuation_snapshot,
        )

        with open_db_session(self.db_path) as db:
            build_monthly_pe(db, years=5, as_of=VALUATION_AS_OF)
            rebuild_valuation_snapshot(db, as_of=VALUATION_AS_OF)
            v_7301 = get_valuation(db, "7301", as_of=VALUATION_AS_OF)
            est_7302 = estimate_eps(db, "7302", as_of=VALUATION_AS_OF)

        # 7301 has negative EPS + 12 rev rows WITH a 2-month gap -> must NOT produce ok_peer_ps!
        self.assertNotEqual(
            v_7301["snapshot"]["status"],
            "ok_peer_ps",
            f"V-ACC-06: 7301 non-contiguous 12M revenue must not pass TTM P/S gate (got {v_7301['snapshot']['status']})",
        )
        # 7302 has 2026-06 yoy=NULL, 2026-03..05 yoy=20.0, unfiled 2026-07 yoy=999.0 -> exact 20.0!
        self.assertAlmostEqual(float(est_7302["revenue_avg_yoy"]), 20.0, places=2)

    # 12. Statutory filing-date exact -1d / 0d cutoffs (05-14/05-15, 08-13/08-14, 11-13/11-14, 03-30/03-31, M+1 09/10)
    def test_statutory_filing_date_exact_minus_1d_vs_0d_boundaries(self) -> None:
        from backend.services.valuation_engine import estimate_eps

        fresh = self.tmp_dir / "statutory.db"
        initialize_db_file(fresh)
        with open_db_session(fresh) as db:
            db.execute(
                text(
                    "INSERT INTO stock_basic(stock_id, name, industry, list_date, type, updated_at) "
                    "VALUES ('8888', '法定期限測試', '電子零組件業', '2015-01-01', 'twse', '2026-07-15')"
                )
            )
            # 2025Q1..Q4 + 2026Q1..Q3 with distinct EPS so we can tell EXACTLY which quarter became visible!
            q_data = [
                ("2024-06-30", 2024, 2, 1.0),
                ("2024-09-30", 2024, 3, 1.0),
                ("2024-12-31", 2024, 4, 1.0),
                ("2025-03-31", 2025, 1, 1.0),
                ("2025-06-30", 2025, 2, 2.0),  # avail 2025-08-14 -> TTM changes from 4.0 to 5.0
                ("2025-09-30", 2025, 3, 3.0),  # avail 2025-11-14 -> TTM changes from 5.0 to 7.0
                ("2025-12-31", 2025, 4, 4.0),  # avail 2026-03-31 -> TTM changes from 7.0 to 10.0
                ("2026-03-31", 2026, 1, 5.0),  # avail 2026-05-15 -> TTM changes from 10.0 to 14.0
            ]
            for d_iso, y, q, ev in q_data:
                db.execute(
                    text(
                        "INSERT INTO quarterly_eps(date, stock_id, eps_basic, source, year, quarter, updated_at) "
                        "VALUES (:d, '8888', :e, 'mops', :y, :q, '2026-07-15')"
                    ),
                    {"d": d_iso, "e": ev, "y": y, "q": q},
                )
            # Monthly revenue: 3 prior filed months (2026-03..05 at 10.0%) + 2026-06 (avail 2026-07-10) at 40.0%!
            db.execute(
                text(
                    "INSERT INTO monthly_revenue(date, stock_id, revenue, revenue_year, revenue_month, yoy_pct, updated_at) "
                    "VALUES ('2026-03-01', '8888', 100000, 2026, 3, 10.0, '2026-04-10'), "
                    "('2026-04-01', '8888', 100000, 2026, 4, 10.0, '2026-05-10'), "
                    "('2026-05-01', '8888', 100000, 2026, 5, 10.0, '2026-06-10'), "
                    "('2026-06-01', '8888', 140000, 2026, 6, 40.0, '2026-07-10')"
                )
            )
            db.commit()

            # Check all 4 quarterly statutory cutoffs: -1d excludes new quarter, 0d includes it!
            cutoffs = [
                (date(2025, 8, 13), 4.0, date(2025, 8, 14), 5.0),
                (date(2025, 11, 13), 5.0, date(2025, 11, 14), 7.0),
                (date(2026, 3, 30), 7.0, date(2026, 3, 31), 10.0),
                (date(2026, 5, 14), 10.0, date(2026, 5, 15), 14.0),
            ]
            for d_before, exp_before, d_on, exp_on in cutoffs:
                est_b = estimate_eps(db, "8888", as_of=d_before, pit_strict=True)
                est_o = estimate_eps(db, "8888", as_of=d_on, pit_strict=True)
                self.assertIsNotNone(est_b["ttm"], f"Expected valid TTM before {d_before}")
                self.assertIsNotNone(est_o["ttm"], f"Expected valid TTM on {d_on}")
                self.assertAlmostEqual(float(est_b["ttm"]), exp_before, places=3, msg=f"Cutoff before {d_before}")
                self.assertAlmostEqual(float(est_o["ttm"]), exp_on, places=3, msg=f"Cutoff on {d_on}")

            # Monthly revenue statutory M+1 10th cutoff: 2026-07-09 uses [10,10,10] -> 10.0%; 2026-07-10 includes June [40,10,10] -> 20.0%!
            rev_b = estimate_eps(db, "8888", as_of=date(2026, 7, 9), pit_strict=True)["revenue_avg_yoy"]
            rev_o = estimate_eps(db, "8888", as_of=date(2026, 7, 10), pit_strict=True)["revenue_avg_yoy"]
            self.assertIsNotNone(rev_b, "Expected 3-month revenue_avg_yoy on 2026-07-09")
            self.assertIsNotNone(rev_o, "Expected 3-month revenue_avg_yoy on 2026-07-10")
            self.assertAlmostEqual(float(rev_b), 10.0, places=2)
            self.assertAlmostEqual(float(rev_o), 20.0, places=2)

    # 13. Consensus governance boundaries (<3 distinct institutions, 180d vs 181d expiry, Q3 vs Q4 rollover, pending RSS & catalyst isolation)
    def test_consensus_governance_distinct_institutions_expiry_rollover_and_isolation(self) -> None:
        from backend.services.valuation_engine import estimate_eps
        from backend.services.valuation_inputs import approved_consensus, valuation_review_queue

        with open_db_session(self.db_path) as db:
            # 7402: 3 rows from ONLY 2 distinct institutions -> NOT recommended, does NOT drive forecast_eps
            c_7402 = approved_consensus(db, "7402", as_of=VALUATION_AS_OF)
            self.assertTrue(c_7402 is None or not c_7402["is_recommended"])
            e_7402 = estimate_eps(db, "7402", as_of=VALUATION_AS_OF)
            self.assertNotEqual(e_7402["forecast_method"], "analyst_consensus")

            # 7403: published 2025-10-01 (>180d before 2026-07-15) -> expired!
            # Boundary check: 2025-10-01 + 180d = 2026-03-30 (valid), + 181d = 2026-03-31 (expired)!
            c_7403_180 = approved_consensus(db, "7403", as_of=date(2026, 3, 30))
            c_7403_181 = approved_consensus(db, "7403", as_of=date(2026, 3, 31))
            self.assertIsNotNone(c_7403_180)
            self.assertTrue(c_7403_180["is_recommended"])
            self.assertIsNone(c_7403_181, "181d old consensus must expire")

            # 7401: target_year=2026 accepted in Q3 (2026-09-30), NOT recommended as primary forward in Q4 (2026-11-15)
            c_7401_q3 = approved_consensus(db, "7401", as_of=date(2026, 9, 30))
            c_7401_q4 = approved_consensus(db, "7401", as_of=date(2026, 11, 15))
            self.assertIsNotNone(c_7401_q3, "V-ACC-07: Current-year consensus must be active in Q3 (2026-09-30)")
            self.assertTrue(c_7401_q3["is_recommended"])
            self.assertTrue(
                c_7401_q4 is None or c_7401_q4.get("target_year") != 2026,
                "V-ACC-07: In Q4 (2026-11-15), current-year 2026 consensus must roll over to next year (2027)",
            )

            # 7404: 3 pending rows -> MUST appear in valuation_review_queue and NEVER drive forecast_eps
            rq = valuation_review_queue(db)
            self.assertIn("7404", {item["stock_id"] for item in rq["items"]})
            e_7404 = estimate_eps(db, "7404", as_of=VALUATION_AS_OF)
            self.assertNotEqual(e_7404["forecast_method"], "analyst_consensus")

            # 3363: approved catalyst must NEVER mutate forecast_eps
            e_3363 = estimate_eps(db, "3363", as_of=VALUATION_AS_OF)
            self.assertLess(float(e_3363["ttm"]), 0.0)
            self.assertLessEqual(float(e_3363["forecast_eps"] or 0.0), 0.0)

    # 14. Zero-volume & NULL-OHLC K-line rows excluded from current_close and monthly_pe
    def test_zero_volume_and_null_ohlc_excluded_from_valuation(self) -> None:
        from backend.services.valuation_engine import (
            build_monthly_pe,
            get_valuation,
            rebuild_valuation_snapshot,
        )

        with open_db_session(self.db_path) as db:
            # Insert a bad zero-volume / spike row on 8358 AFTER 2026-07-15 (on 2026-07-16) and a NULL-open row
            db.execute(
                text(
                    "INSERT OR REPLACE INTO kline_technical(date, stock_id, open, high, low, close, volume) "
                    "VALUES ('2026-07-16', '8358', 9999.0, 9999.0, 9999.0, 9999.0, 0), "
                    "('2026-07-17', '8358', NULL, 9999.0, 9999.0, 9999.0, 5000)"
                )
            )
            db.commit()
            build_monthly_pe(db, years=5, as_of=date(2026, 7, 17))
            rebuild_valuation_snapshot(db, as_of=date(2026, 7, 17))
            val = get_valuation(db, "8358", as_of=date(2026, 7, 17))

        assert_all_finite(self, val)
        self.assertAlmostEqual(
            float(val["snapshot"]["current_close"]),
            150.0,
            places=2,
            msg="Zero-volume and NULL-OHLC K-line rows must be excluded from current_close",
        )

    # 15. daily_market_valuation HTTP failure is fail-soft in ensure_valuation_inputs
    def test_daily_market_valuation_http_failure_is_fail_soft(self) -> None:
        from backend.services.refresh_pipeline import ensure_valuation_inputs

        def always_fail_dmv(self_sess: Any, method: str, url: str, **kwargs: Any) -> Any:
            if "BWIBBU_ALL" in url or "peratio_analysis" in url:
                raise ConnectionError("simulated TWSE/TPEx outage")
            raise ConnectionError("offline test mode")

        with (
            patch_taipei_today(VALUATION_AS_OF),
            patch("requests.sessions.Session.request", always_fail_dmv),
            patch("time.sleep", lambda *_a, **_k: None),
        ):
            with open_db_session(self.db_path) as db:
                res = ensure_valuation_inputs(db)

        self.assertIsInstance(res, dict, "V-ACC-05: ensure_valuation_inputs must remain fail-soft when upstream HTTP fails")
        assert_all_finite(self, res)


if __name__ == "__main__":
    unittest.main()
