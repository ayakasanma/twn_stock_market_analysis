import copy
import unittest
import time
from unittest.mock import patch

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from scripts.export_static_api import (
    EXPECTED_STRATEGY_FAMILIES,
    StaticApiExporter,
    all_global_stock_symbols,
    available_static_chart_anchor_ids,
    validate_market_stock_universe,
    validate_global_stock_cache_coverage,
    validate_required_stock_assets,
    validate_static_asset_completeness,
    validate_static_analysis_coverage,
    validate_static_kline_coverage,
    validate_strategy_lab_payload,
    ordered_stock_export_bundles,
)
from scripts.ops.oci_pipeline import EXPECTED_STRATEGY_FAMILY_IDS
from scripts.ops.oci_pipeline import EXPECTED_STRATEGY_MODEL_VERSION
from backend.services.strategy_lab import MODEL_VERSION


def canonical_right_side_variant(
    *,
    regime_avg=0.1,
    regime_profit_factor=1.01,
    recent_avg=0.1,
    recent_profit_factor=1.01,
):
    return {
        "id": "signed_volume_right_side",
        "family": "signed_volume_continuation",
        "direction": "long",
        "entry_policy": "next_session_stop_limit",
        "stop_pct": 10.0,
        "metrics": {"status": "ready", "sample_count": 40},
        "fixed_rule_temporal_validation": {
            "start_year": 2021,
            "evidence_class": "retrospective_temporal_validation_not_untouched_prospective_oos",
            "metrics": {
                "status": "ready",
                "sample_count": 30,
                "avg_return_pct": 0.1,
                "profit_factor": 1.01,
            },
            "by_regime": [
                {
                    "regime": "bear_high_vol",
                    "sample_count": 100,
                    "avg_return_pct": regime_avg,
                    "profit_factor": regime_profit_factor,
                }
            ],
        },
        "recent_12m": {
            "sample_count": 100,
            "avg_return_pct": recent_avg,
            "profit_factor": recent_profit_factor,
        },
    }


def canonical_right_side_gate():
    return {
        "status": "pass",
        "actionable": True,
        "direction": "long",
        "sample_count": 30,
        "avg_return_pct": 0.1,
        "profit_factor": 1.01,
        "minimum_sample_count": 30,
        "minimum_avg_return_pct_exclusive": 0.0,
        "minimum_profit_factor_exclusive": 1.0,
        "reason_codes": [],
        "scope": "fixed_rule_temporal_validation",
        "evidence_class": "retrospective_temporal_validation_not_untouched_prospective_oos",
        "start_year": 2021,
        "entry_policy": "next_session_stop_limit",
    }


def bind_canonical_right_side(payload, candidate, *, variant=None):
    variant = variant or canonical_right_side_variant()
    candidate.update(
        {
            "strategy_id": variant["id"],
            "family": variant["family"],
            "qualified_count": 1,
            "confluence_count": 1,
            "confluence_families": [variant["family"]],
            "confluence_strategies": [variant["id"]],
        }
    )
    candidate["right_side"]["stop_pct"] = variant["stop_pct"]
    candidate["evidence_gate"] = canonical_right_side_gate()
    payload["variants"].append(variant)
    payload["current_signals"] = [candidate]
    payload["evidence_policy"]["right_side_variant_gates"] = {
        variant["id"]: candidate["evidence_gate"]
    }


def canonical_static_right_side_payload():
    decisions = [
        {
            "stock_id": f"{1000 + index:04d}",
            "market_view": {"stance": "bullish", "score": 20.0, "coverage_ratio": 0.6},
        }
        for index in range(95)
    ]
    candidate = {
        "stock_id": "1000",
        "as_of": "2026-08-04",
        "signal_date": "2026-08-04",
        "regime": "bear_high_vol",
        "decision": "buy_on_confirmation",
        "chase": "chase_allowed",
        "execution_lane": "right_side",
        "entry": {"range": [100.0, 102.0], "valid_bars": 1},
        "exit": {"stop": 91.8, "targets": []},
        "right_side": {
            "status": "actionable",
            "trigger_price": 100.0,
            "chase_cap": 102.0,
            "stop": 91.8,
            "entry_policy": "next_session_stop_limit",
            "market_regime_multiplier": 0.35,
            "chip_position_multiplier": 1.0,
            "effective_position_multiplier": 0.35,
            "max_position_pct": 3.0,
            "effective_max_position_pct": 1.05,
            "starter_pct_of_planned_position": 25,
            "suggested_initial_position_pct": 0.263,
            "regime_evidence": {
                "regime": "bear_high_vol",
                "sample_count": 100,
                "avg_return_pct": 0.1,
                "profit_factor": 1.01,
            },
            "criteria": [
                {"id": key, "state": "pass"}
                for key in (
                    "fixed_rule_temporal_validation",
                    "current_regime_evidence",
                    "market_view",
                    "trend_alignment",
                    "relative_strength",
                    "breakout_location",
                    "orderly_volume",
                    "controlled_day_move",
                )
            ],
        },
        "chip_confirmation": {"status": "pass"},
        "exit_alert": {"triggered": False, "status": "available"},
    }
    payload = {
        "status": "ready",
        "model_version": "warrant-brother-open-data-v8",
        "as_of": "2026-08-04",
        "regime": {"regime": "bear_high_vol"},
        "families": [
            {"family": family, "metrics": {"status": "ready", "sample_count": 40}}
            for family in sorted(EXPECTED_STRATEGY_FAMILIES)
        ],
        "variants": [
            {"family": family, "metrics": {"sample_count": 40}}
            for family in sorted(EXPECTED_STRATEGY_FAMILIES)
        ],
        "evidence_policy": {"actionable_long_family_count": 2},
        "stock_decisions": decisions,
        "right_side_candidates": [candidate],
        "right_side_summary": {
            "candidate_count": 1,
            "actionable_count": 1,
            "conditional_count": 0,
            "status_counts": {"actionable": 1},
        },
    }
    bind_canonical_right_side(payload, candidate)
    payload["current_signals"] = [copy.deepcopy(candidate)]
    return payload, candidate


class StaticExportQualityTests(unittest.TestCase):
    def test_v8_static_contract_binds_date_tick_stop_evidence_and_confluence(self):
        payload, candidate = canonical_static_right_side_payload()
        validate_strategy_lab_payload(payload, 100, expected_as_of="2026-08-04")

        mutations = (
            lambda: payload.update(as_of="2026-08-03"),
            lambda: candidate["right_side"].update(trigger_price=100.1),
            lambda: candidate["entry"].update(range=[100.1, 102.0]),
            lambda: (
                candidate["right_side"].update(stop=90.0),
                candidate["exit"].update(stop=90.0),
            ),
            lambda: candidate["evidence_gate"].update(avg_return_pct=99.0),
            lambda: candidate.update(confluence_count=999),
        )
        for mutate in mutations:
            with self.subTest(mutation=mutate):
                mutated, mutated_candidate = canonical_static_right_side_payload()
                payload.clear()
                payload.update(mutated)
                candidate = mutated_candidate
                mutate()
                with self.assertRaisesRegex(RuntimeError, "invalid_right_side"):
                    validate_strategy_lab_payload(payload, 100, expected_as_of="2026-08-04")

    def test_v8_static_contract_rejects_same_id_different_legal_price_band(self):
        payload, candidate = canonical_static_right_side_payload()
        candidate["entry"]["range"] = [100.5, 102.0]
        candidate["right_side"]["trigger_price"] = 100.5

        with self.assertRaisesRegex(RuntimeError, "invalid_right_side"):
            validate_strategy_lab_payload(payload, 100, expected_as_of="2026-08-04")

    def test_v8_static_contract_recomputes_regime_and_recent_variant_evidence(self):
        payload, candidate = canonical_static_right_side_payload()
        variant = next(item for item in payload["variants"] if item.get("id"))
        variant["fixed_rule_temporal_validation"]["by_regime"][0]["avg_return_pct"] = -1.0

        with self.assertRaisesRegex(RuntimeError, "invalid_right_side"):
            validate_strategy_lab_payload(payload, 100, expected_as_of="2026-08-04")

    def test_stable_chart_anchors_do_not_depend_on_mutable_rankings(self):
        engine = create_engine("sqlite://")
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    CREATE TABLE kline_technical (
                        date TEXT NOT NULL,
                        stock_id TEXT NOT NULL,
                        close REAL,
                        PRIMARY KEY (date, stock_id)
                    )
                    """
                )
            )
            conn.execute(
                text(
                    """
                    INSERT INTO kline_technical(date, stock_id, close) VALUES
                    ('2026-07-30', '0050', 52.5),
                    ('2026-07-30', '0052', 148.4),
                    ('2026-07-30', '0056', 38.2),
                    ('2026-07-30', '2330', 1200),
                    ('2026-07-30', '00919', 0)
                    """
                )
            )
        with Session(engine) as db:
            self.assertEqual(available_static_chart_anchor_ids(db), ["0050", "0052", "0056"])

    def test_export_and_site_contracts_require_the_same_family_ids(self):
        self.assertEqual(tuple(sorted(EXPECTED_STRATEGY_FAMILIES)), EXPECTED_STRATEGY_FAMILY_IDS)
        self.assertEqual(MODEL_VERSION, EXPECTED_STRATEGY_MODEL_VERSION)

    def test_v9_preserves_exact_right_side_summary_validation(self):
        payload, _ = canonical_static_right_side_payload()
        payload["model_version"] = MODEL_VERSION
        validate_strategy_lab_payload(payload, 100, expected_as_of="2026-08-04")
        payload["right_side_summary"]["actionable_count"] = 0

        with self.assertRaisesRegex(RuntimeError, "invalid_right_side"):
            validate_strategy_lab_payload(payload, 100, expected_as_of="2026-08-04")

    def test_parallel_stock_bundles_preserve_manifest_order(self):
        def producer(stock_id):
            if stock_id == "1001":
                time.sleep(0.03)
            return {"stock_id": stock_id}

        rows = list(
            ordered_stock_export_bundles(
                ["1001", "1002", "1003", "1004"],
                workers=3,
                producer=producer,
            )
        )
        self.assertEqual([row["stock_id"] for row in rows], ["1001", "1002", "1003", "1004"])

    def test_global_export_universe_comes_from_taxonomy_not_cache(self):
        with patch(
            "scripts.export_static_api.listed_global_leader_symbols",
            return_value={"nvda", "005930.ks", "NVDA"},
        ):
            self.assertEqual(all_global_stock_symbols(object()), ["005930.KS", "NVDA"])

    def test_global_cache_gate_blocks_cold_or_wide_partial_cache(self):
        expected = [f"G{idx:03d}" for idx in range(100)]
        with self.assertRaisesRegex(RuntimeError, "global cache coverage failed: 100/100"):
            validate_global_stock_cache_coverage(expected, [])
        with self.assertRaisesRegex(RuntimeError, "global cache coverage failed: 3/100"):
            validate_global_stock_cache_coverage(expected, expected[:-3])

        self.assertEqual(
            validate_global_stock_cache_coverage(expected, expected[:-2]),
            {
                "configured_global_stock_count": 100,
                "cached_global_stock_count": 98,
                "global_cache_missing_stock_count": 2,
                "global_cache_missing_stock_allowed": 2,
                "global_cache_gate_enforced": True,
            },
        )
        self.assertFalse(
            validate_global_stock_cache_coverage(expected, [], enforce=False)[
                "global_cache_gate_enforced"
            ]
        )

    def test_global_export_authority_excludes_taiwan_and_commodity_leaders(self):
        symbols = set(all_global_stock_symbols())
        self.assertIn("NVDA", symbols)
        self.assertNotIn("2330", symbols)
        self.assertNotIn("HG=F", symbols)
        self.assertNotIn("GC=F", symbols)

    def test_large_analysis_fallback_regression_blocks_deployment(self):
        exporter = StaticApiExporter.__new__(StaticApiExporter)
        exporter.urls = [
            {
                "url": f"/api/stocks/{1000 + idx}/analysis",
                "source": "fallback",
                "error": "missing bind parameter",
            }
            for idx in range(20)
        ]
        with self.assertRaisesRegex(RuntimeError, "static analysis coverage failed"):
            validate_static_analysis_coverage(exporter, 1000)

    def test_small_fallback_count_is_reported(self):
        exporter = StaticApiExporter.__new__(StaticApiExporter)
        exporter.urls = [
            {"url": "/api/stocks/2330/analysis", "source": "computed"},
            {"url": "/api/stocks/8358/analysis", "source": "fallback", "error": "example"},
        ]
        self.assertEqual(
            validate_static_analysis_coverage(exporter, 1000),
            {"analysis_fallback_count": 1, "analysis_fallback_allowed": 10},
        )

    def test_large_export_requires_ready_strategy_lab_with_enough_evidence(self):
        with self.assertRaisesRegex(RuntimeError, "strategy lab coverage failed"):
            validate_strategy_lab_payload(
                {
                    "status": "ready",
                    "families": [{"family": "breakout"}] * 3,
                    "variants": [{"metrics": {"sample_count": 29}}] * 10,
                },
                1000,
            )

    def test_market_universe_gate_blocks_narrow_or_missing_regression_stock(self):
        with self.assertRaisesRegex(RuntimeError, "too small"):
            validate_market_stock_universe(["2330"], minimum=1000, required_stock_ids=["8358"])
        with self.assertRaisesRegex(RuntimeError, "missing required"):
            validate_market_stock_universe(
                [f"{1000 + idx:04d}" for idx in range(1000)],
                minimum=1000,
                required_stock_ids=["8358"],
            )

    def test_required_regression_stock_cannot_hide_inside_global_tolerance(self):
        exporter = StaticApiExporter.__new__(StaticApiExporter)
        exporter.urls = [
            {"url": "/api/stocks/8358/kline?limit=360&tf=D", "source": "computed"},
            {"url": "/api/stocks/8358/kline?limit=200&tf=W", "source": "computed"},
            {"url": "/api/stocks/8358/kline?limit=120&tf=M", "source": "computed"},
            {
                "url": "/api/stocks/8358/analysis",
                "source": "fallback",
                "error": "regression",
            },
        ]
        with self.assertRaisesRegex(RuntimeError, "required stock static assets failed"):
            validate_required_stock_assets(exporter, ["8358"])

        exporter.urls[-1] = {"url": "/api/stocks/8358/analysis", "source": "computed"}
        self.assertEqual(
            validate_required_stock_assets(exporter, ["8358"]),
            {"required_stock_asset_ids": ["8358"], "required_stock_asset_count": 4},
        )

    def test_per_symbol_asset_completeness_rejects_missing_or_duplicate_urls(self):
        exporter = StaticApiExporter.__new__(StaticApiExporter)
        exporter.urls = []
        with self.assertRaisesRegex(RuntimeError, "asset completeness failed"):
            validate_static_asset_completeness(exporter, ["8358"], ["NVDA"])

        exporter.urls = [
            {"url": url, "source": "computed"}
            for url in [
                "/api/stocks/8358/kline?limit=360&tf=D",
                "/api/stocks/8358/kline?limit=200&tf=W",
                "/api/stocks/8358/kline?limit=120&tf=M",
                "/api/stocks/8358/analysis",
                "/api/stocks/NVDA/kline?limit=360&tf=D",
                "/api/stocks/NVDA/kline?limit=200&tf=W",
                "/api/stocks/NVDA/kline?limit=120&tf=M",
            ]
        ]
        self.assertEqual(
            validate_static_asset_completeness(exporter, ["8358"], ["NVDA"]),
            {"expected_taiwan_stock_asset_count": 4, "expected_global_stock_asset_count": 3},
        )
        exporter.urls.append(dict(exporter.urls[0]))
        with self.assertRaisesRegex(RuntimeError, "duplicates"):
            validate_static_asset_completeness(exporter, ["8358"], ["NVDA"])

    def test_large_kline_fallback_regression_blocks_deployment(self):
        exporter = StaticApiExporter.__new__(StaticApiExporter)
        exporter.urls = [
            {
                "url": f"/api/stocks/{1000 + idx}/kline?limit=360&tf=D",
                "source": "fallback",
                "empty": True,
            }
            for idx in range(20)
        ]
        with self.assertRaisesRegex(RuntimeError, "static K-line coverage failed"):
            validate_static_kline_coverage(exporter, 1000, [])

    def test_ready_strategy_lab_quality_is_reported(self):
        decisions = [
            {
                "stock_id": f"{1000 + idx:04d}",
                "market_view": {"stance": "bullish", "score": 20.0, "coverage_ratio": 0.5},
            }
            for idx in range(995)
        ]
        payload = {
            "status": "ready",
            "families": [
                {"family": family, "metrics": {"status": "ready", "sample_count": 40}}
                for family in sorted(EXPECTED_STRATEGY_FAMILIES)
            ],
            "variants": [
                {"family": family, "metrics": {"sample_count": 40}}
                for family in sorted(EXPECTED_STRATEGY_FAMILIES)
            ],
            "current_count": 17,
            "evidence_policy": {"actionable_long_family_count": 2},
            "decision_count": len(decisions),
            "stock_decisions": decisions,
        }
        self.assertEqual(
            validate_strategy_lab_payload(payload, 1000),
            {
                "strategy_lab_status": "ready",
                "strategy_lab_ready_variants": len(EXPECTED_STRATEGY_FAMILIES),
                "strategy_lab_family_count": len(EXPECTED_STRATEGY_FAMILIES),
                "strategy_lab_family_ids": sorted(EXPECTED_STRATEGY_FAMILIES),
                "strategy_lab_current_count": 17,
                "strategy_lab_actionable_long_family_count": 2,
                "strategy_lab_decision_count": 995,
                "strategy_lab_market_view_count": 995,
                "strategy_lab_quarantined_decision_count": 0,
            },
        )
        payload["families"].append(dict(payload["families"][0]))
        with self.assertRaisesRegex(RuntimeError, "duplicate_families=True"):
            validate_strategy_lab_payload(payload, 1000)
        payload["families"].pop()
        payload["families"].append({"family": "unexpected", "metrics": {"sample_count": 40}})
        with self.assertRaisesRegex(RuntimeError, "extra_families=\\['unexpected'\\]"):
            validate_strategy_lab_payload(payload, 1000)
        payload["families"].pop()
        payload["evidence_policy"]["actionable_long_family_count"] = 0
        with self.assertRaisesRegex(RuntimeError, "actionable_long_families=0"):
            validate_strategy_lab_payload(payload, 1000)

    def test_v8_static_contract_accepts_only_consistent_actionable_right_side_plan(self):
        decisions = [
            {
                "stock_id": f"{1000 + idx:04d}",
                "market_view": {"stance": "bullish", "score": 20.0, "coverage_ratio": 0.6},
            }
            for idx in range(995)
        ]
        candidate = {
            "stock_id": "1000",
            "as_of": "2026-08-04",
            "signal_date": "2026-08-04",
            "regime": "bear_high_vol",
            "decision": "buy_on_confirmation",
            "chase": "chase_allowed",
            "execution_lane": "right_side",
            "entry": {
                "range": [100.0, 102.0],
                "valid_bars": 1,
                "trigger": "next-session stop-limit band",
            },
            "exit": {"stop": 91.8, "targets": []},
            "right_side": {
                "status": "actionable",
                "trigger_price": 100.0,
                "chase_cap": 102.0,
                "stop": 91.8,
                "entry_policy": "next_session_stop_limit",
                "market_regime_multiplier": 0.35,
                "chip_position_multiplier": 1.0,
                "effective_position_multiplier": 0.35,
                "max_position_pct": 3.0,
                "effective_max_position_pct": 1.05,
                "starter_pct_of_planned_position": 25,
                "suggested_initial_position_pct": 0.263,
                "regime_evidence": {
                    "regime": "bear_high_vol",
                    "sample_count": 100,
                    "avg_return_pct": 0.1,
                    "profit_factor": 1.01,
                },
                "criteria": [
                    {"id": "fixed_rule_temporal_validation", "state": "pass"},
                    {"id": "current_regime_evidence", "state": "pass"},
                    {"id": "market_view", "state": "pass"},
                    {"id": "trend_alignment", "state": "pass"},
                    {"id": "relative_strength", "state": "pass"},
                    {"id": "breakout_location", "state": "pass"},
                    {"id": "orderly_volume", "state": "pass"},
                    {"id": "controlled_day_move", "state": "pass"},
                ],
            },
            "evidence_gate": {
                "actionable": True,
                "scope": "fixed_rule_temporal_validation",
                "evidence_class": "retrospective_temporal_validation_not_untouched_prospective_oos",
                "sample_count": 30,
                "avg_return_pct": 0.1,
                "profit_factor": 1.01,
            },
            "chip_confirmation": {"status": "pass"},
            "exit_alert": {"triggered": False, "status": "available"},
        }
        payload = {
            "status": "ready",
            "model_version": "warrant-brother-open-data-v8",
            "as_of": "2026-08-04",
            "regime": {"regime": "bear_high_vol"},
            "families": [
                {"family": family, "metrics": {"status": "ready", "sample_count": 40}}
                for family in sorted(EXPECTED_STRATEGY_FAMILIES)
            ],
            "variants": [
                {"family": family, "metrics": {"sample_count": 40}}
                for family in sorted(EXPECTED_STRATEGY_FAMILIES)
            ],
            "current_count": 1,
            "evidence_policy": {"actionable_long_family_count": 2},
            "stock_decisions": decisions,
            "right_side_candidates": [candidate],
            "right_side_summary": {
                "candidate_count": 1,
                "actionable_count": 1,
                "conditional_count": 0,
                "status_counts": {"actionable": 1},
            },
        }
        bind_canonical_right_side(payload, candidate)
        canonical_candidate = copy.deepcopy(candidate)
        canonical_signals = copy.deepcopy(payload["current_signals"])
        canonical_gate = copy.deepcopy(candidate["evidence_gate"])

        validation = validate_strategy_lab_payload(payload, 1000)

        self.assertEqual(validation["strategy_lab_right_side_actionable_count"], 1)
        self.assertEqual(validation["strategy_lab_right_side_conditional_count"], 0)

        candidate["evidence_gate"] = {
            "actionable": False,
            "scope": "fixed_rule_temporal_validation",
            "evidence_class": "retrospective_temporal_validation_not_untouched_prospective_oos",
        }
        with self.assertRaisesRegex(RuntimeError, "invalid_right_side"):
            validate_strategy_lab_payload(payload, 1000)

        candidate.clear()
        candidate.update(copy.deepcopy(canonical_candidate))
        payload["current_signals"] = copy.deepcopy(canonical_signals)
        payload["evidence_policy"]["right_side_variant_gates"][candidate["strategy_id"]] = copy.deepcopy(
            canonical_gate
        )

        candidate["evidence_gate"] = {
            "actionable": True,
            "scope": "family_walk_forward",
            "evidence_class": "retrospective_temporal_validation_not_untouched_prospective_oos",
        }
        with self.assertRaisesRegex(RuntimeError, "invalid_right_side"):
            validate_strategy_lab_payload(payload, 1000)

        candidate["evidence_gate"]["scope"] = "fixed_rule_temporal_validation"
        candidate["evidence_gate"]["evidence_class"] = None
        with self.assertRaisesRegex(RuntimeError, "invalid_right_side"):
            validate_strategy_lab_payload(payload, 1000)

        candidate["evidence_gate"]["evidence_class"] = (
            "retrospective_temporal_validation_not_untouched_prospective_oos"
        )
        candidate["evidence_gate"].update(
            sample_count=30,
            avg_return_pct=0.1,
            profit_factor=1.01,
        )
        candidate["right_side"]["criteria"][1]["state"] = "fail"
        with self.assertRaisesRegex(RuntimeError, "invalid_right_side"):
            validate_strategy_lab_payload(payload, 1000)

        candidate["right_side"]["criteria"][1]["state"] = "pass"
        inconsistent_execution_fields = (
            (candidate["entry"], "valid_bars", 2),
            (candidate["right_side"], "trigger_price", 99.0),
            (candidate["right_side"], "chase_cap", 103.0),
            (candidate["right_side"], "stop", 91.0),
            (candidate["right_side"], "entry_policy", "next_session_open"),
        )
        for target, key, invalid_value in inconsistent_execution_fields:
            with self.subTest(field=key):
                original_value = target[key]
                target[key] = invalid_value
                with self.assertRaisesRegex(RuntimeError, "invalid_right_side"):
                    validate_strategy_lab_payload(payload, 1000)
                target[key] = original_value

        candidate["right_side"]["stop"] = 101.0
        candidate["exit"]["stop"] = 101.0
        with self.assertRaisesRegex(RuntimeError, "invalid_right_side"):
            validate_strategy_lab_payload(payload, 1000)

        candidate["right_side"]["stop"] = 91.8
        candidate["exit"]["stop"] = 91.8
        inconsistent_position_fields = (
            ("effective_position_multiplier", 0.40),
            ("effective_max_position_pct", 1.20),
            ("suggested_initial_position_pct", 0.30),
        )
        for key, invalid_value in inconsistent_position_fields:
            with self.subTest(field=key):
                original_value = candidate["right_side"][key]
                candidate["right_side"][key] = invalid_value
                with self.assertRaisesRegex(RuntimeError, "invalid_right_side"):
                    validate_strategy_lab_payload(payload, 1000)
                candidate["right_side"][key] = original_value

        candidate["right_side"]["stop"] = -1.0
        candidate["exit"]["stop"] = -1.0
        with self.assertRaisesRegex(RuntimeError, "invalid_right_side"):
            validate_strategy_lab_payload(payload, 1000)
        candidate["right_side"]["stop"] = 91.8
        candidate["exit"]["stop"] = 91.8

        raw_evidence_tampering = (
            (candidate["evidence_gate"], "sample_count", 29),
            (candidate["evidence_gate"], "avg_return_pct", 0.0),
            (candidate["evidence_gate"], "profit_factor", 1.0),
            (candidate["right_side"]["regime_evidence"], "sample_count", 99),
            (candidate["right_side"]["regime_evidence"], "avg_return_pct", 0.0),
            (candidate["right_side"]["regime_evidence"], "profit_factor", 1.0),
            (candidate, "as_of", "2026-08-03"),
            (candidate, "signal_date", "2026-08-03"),
        )
        for target, key, invalid_value in raw_evidence_tampering:
            with self.subTest(tampered_field=key, value=invalid_value):
                original_value = target[key]
                target[key] = invalid_value
                with self.assertRaisesRegex(RuntimeError, "invalid_right_side"):
                    validate_strategy_lab_payload(payload, 1000)
                target[key] = original_value

    def test_v8_static_contract_rejects_right_side_summary_or_chip_mismatch(self):
        decisions = [
            {
                "stock_id": f"{1000 + idx:04d}",
                "market_view": {"stance": "bullish", "score": 20.0, "coverage_ratio": 0.6},
            }
            for idx in range(995)
        ]
        candidate = {
            "stock_id": "1000",
            "as_of": "2026-08-04",
            "signal_date": "2026-08-04",
            "regime": "bear_high_vol",
            "decision": "buy_on_confirmation",
            "chase": "chase_allowed",
            "execution_lane": "right_side",
            "entry": {
                "range": [100.0, 102.0],
                "valid_bars": 1,
                "trigger": "next-session stop-limit band",
            },
            "exit": {"stop": 91.8, "targets": []},
            "right_side": {
                "status": "conditional",
                "trigger_price": 100.0,
                "chase_cap": 102.0,
                "stop": 91.8,
                "entry_policy": "next_session_stop_limit",
                "market_regime_multiplier": 0.35,
                "chip_position_multiplier": 0.5,
                "effective_position_multiplier": 0.175,
                "max_position_pct": 3.0,
                "effective_max_position_pct": 0.525,
                "starter_pct_of_planned_position": 25,
                "suggested_initial_position_pct": 0.131,
                "regime_evidence": {
                    "regime": "bear_high_vol",
                    "sample_count": 100,
                    "avg_return_pct": 0.1,
                    "profit_factor": 1.01,
                },
                "criteria": [
                    {"id": "fixed_rule_temporal_validation", "state": "pass"},
                    {"id": "current_regime_evidence", "state": "pass"},
                    {"id": "market_view", "state": "pass"},
                    {"id": "trend_alignment", "state": "pass"},
                    {"id": "relative_strength", "state": "pass"},
                    {"id": "breakout_location", "state": "pass"},
                    {"id": "orderly_volume", "state": "pass"},
                    {"id": "controlled_day_move", "state": "pass"},
                ],
            },
            "evidence_gate": {
                "actionable": True,
                "scope": "fixed_rule_temporal_validation",
                "evidence_class": "retrospective_temporal_validation_not_untouched_prospective_oos",
                "sample_count": 30,
                "avg_return_pct": 0.1,
                "profit_factor": 1.01,
            },
            "chip_confirmation": {"status": "pass"},
            "exit_alert": {"triggered": False, "status": "available"},
        }
        payload = {
            "status": "ready",
            "model_version": "warrant-brother-open-data-v8",
            "as_of": "2026-08-04",
            "regime": {"regime": "bear_high_vol"},
            "families": [
                {"family": family, "metrics": {"status": "ready", "sample_count": 40}}
                for family in sorted(EXPECTED_STRATEGY_FAMILIES)
            ],
            "variants": [
                {"family": family, "metrics": {"sample_count": 40}}
                for family in sorted(EXPECTED_STRATEGY_FAMILIES)
            ],
            "evidence_policy": {"actionable_long_family_count": 2},
            "stock_decisions": decisions,
            "right_side_candidates": [candidate],
            "right_side_summary": {
                "candidate_count": 1,
                "actionable_count": 0,
                "conditional_count": 0,
                "status_counts": {"conditional": 1},
            },
        }

        with self.assertRaisesRegex(RuntimeError, "invalid_right_side"):
            validate_strategy_lab_payload(payload, 1000)

    def test_v8_static_contract_recomputes_experimental_pilot_evidence(self):
        decisions = [
            {
                "stock_id": f"{1000 + idx:04d}",
                "market_view": {"stance": "bullish", "score": 20.0, "coverage_ratio": 0.6},
            }
            for idx in range(995)
        ]
        candidate = {
            "stock_id": "1000",
            "as_of": "2026-08-04",
            "signal_date": "2026-08-04",
            "regime": "bear_high_vol",
            "decision": "buy_on_confirmation",
            "chase": "chase_allowed",
            "execution_lane": "right_side",
            "entry": {
                "range": [100.0, 102.0],
                "valid_bars": 1,
                "trigger": "next-session stop-limit band",
            },
            "exit": {"stop": 91.8, "targets": []},
            "right_side": {
                "status": "experimental_pilot",
                "risk_class": "counter_regime_experimental",
                "trigger_price": 100.0,
                "chase_cap": 102.0,
                "stop": 91.8,
                "entry_policy": "next_session_stop_limit",
                "market_regime_multiplier": 0.25,
                "chip_position_multiplier": 1.0,
                "effective_position_multiplier": 0.25,
                "max_position_pct": 2.0,
                "effective_max_position_pct": 0.5,
                "starter_pct_of_planned_position": 50,
                "suggested_initial_position_pct": 0.25,
                "criteria": [
                    {"id": "fixed_rule_temporal_validation", "state": "pass"},
                    {"id": "current_regime_evidence", "state": "fail"},
                    {"id": "market_view", "state": "pass"},
                    {"id": "trend_alignment", "state": "pass"},
                    {"id": "relative_strength", "state": "pass"},
                    {"id": "breakout_location", "state": "pass"},
                    {"id": "orderly_volume", "state": "pass"},
                    {"id": "controlled_day_move", "state": "pass"},
                ],
                "regime_evidence": {
                    "regime": "bear_high_vol",
                    "sample_count": 100,
                    "avg_return_pct": -0.499,
                    "profit_factor": 0.9,
                },
                "pilot_safety": {
                    "regime_not_catastrophic": True,
                    "regime_avg_return_floor_exclusive_pct": -0.5,
                    "regime_profit_factor_floor_inclusive": 0.9,
                    "recent_12m_pass": True,
                    "recent_12m": {
                        "sample_count": 100,
                        "avg_return_pct": 0.001,
                        "profit_factor": 1.001,
                    },
                    "recent_minimum_sample_count": 100,
                },
            },
            "evidence_gate": {
                "actionable": True,
                "scope": "fixed_rule_temporal_validation",
                "evidence_class": "retrospective_temporal_validation_not_untouched_prospective_oos",
                "sample_count": 30,
                "avg_return_pct": 0.1,
                "profit_factor": 1.01,
            },
            "chip_confirmation": {"status": "pass"},
            "exit_alert": {"triggered": False, "status": "available"},
        }
        payload = {
            "status": "ready",
            "model_version": "warrant-brother-open-data-v8",
            "as_of": "2026-08-04",
            "regime": {"regime": "bear_high_vol"},
            "families": [
                {"family": family, "metrics": {"status": "ready", "sample_count": 40}}
                for family in sorted(EXPECTED_STRATEGY_FAMILIES)
            ],
            "variants": [
                {"family": family, "metrics": {"sample_count": 40}}
                for family in sorted(EXPECTED_STRATEGY_FAMILIES)
            ],
            "current_count": 1,
            "evidence_policy": {"actionable_long_family_count": 2},
            "stock_decisions": decisions,
            "right_side_candidates": [candidate],
            "right_side_summary": {
                "candidate_count": 1,
                "actionable_count": 0,
                "conditional_count": 0,
                "experimental_pilot_count": 1,
                "status_counts": {"experimental_pilot": 1},
            },
        }
        bind_canonical_right_side(
            payload,
            candidate,
            variant=canonical_right_side_variant(
                regime_avg=-0.499,
                regime_profit_factor=0.9,
                recent_avg=0.001,
                recent_profit_factor=1.001,
            ),
        )

        validation = validate_strategy_lab_payload(payload, 1000)
        self.assertEqual(validation["strategy_lab_right_side_experimental_pilot_count"], 1)

        raw_variant = next(item for item in payload["variants"] if item.get("id"))
        raw_recent = raw_variant["recent_12m"]
        original_recent_avg = raw_recent["avg_return_pct"]
        raw_recent["avg_return_pct"] = -1.0
        with self.assertRaisesRegex(RuntimeError, "invalid_right_side"):
            validate_strategy_lab_payload(payload, 1000)
        raw_recent["avg_return_pct"] = original_recent_avg

        invalid_values = (
            (payload["regime"], "regime", "bull_high_vol"),
            (candidate["right_side"]["regime_evidence"], "sample_count", 99),
            (candidate["right_side"]["regime_evidence"], "avg_return_pct", -0.5),
            (candidate["right_side"]["regime_evidence"], "profit_factor", 0.899),
            (candidate["right_side"]["pilot_safety"]["recent_12m"], "sample_count", 99),
            (candidate["right_side"]["pilot_safety"]["recent_12m"], "avg_return_pct", 0.0),
            (candidate["right_side"]["pilot_safety"]["recent_12m"], "profit_factor", 1.0),
        )
        for target, key, invalid_value in invalid_values:
            with self.subTest(field=key, value=invalid_value):
                original_value = target[key]
                target[key] = invalid_value
                with self.assertRaisesRegex(RuntimeError, "invalid_right_side"):
                    validate_strategy_lab_payload(payload, 1000)
                target[key] = original_value

    def test_v8_static_contract_keeps_blocked_exit_data_non_executable(self):
        decisions = [
            {
                "stock_id": f"{1000 + idx:04d}",
                "market_view": {"stance": "bullish", "score": 20.0, "coverage_ratio": 0.6},
            }
            for idx in range(995)
        ]
        candidate = {
            "stock_id": "1000",
            "as_of": "2026-08-04",
            "signal_date": "2026-08-04",
            "decision": "wait_chip_confirmation",
            "chase": "do_not_chase",
            "execution_lane": "confirmation",
            "entry": {"range": [], "valid_bars": 0},
            "exit": {"stop": None, "targets": []},
            "right_side": {"status": "blocked_exit_data"},
            "exit_alert": {
                "triggered": False,
                "status": "insufficient",
                "reason_codes": ["material_exit_inputs_incomplete"],
            },
        }
        payload = {
            "status": "ready",
            "model_version": "warrant-brother-open-data-v8",
            "as_of": "2026-08-04",
            "families": [
                {"family": family, "metrics": {"status": "ready", "sample_count": 40}}
                for family in sorted(EXPECTED_STRATEGY_FAMILIES)
            ],
            "variants": [
                {"family": family, "metrics": {"sample_count": 40}}
                for family in sorted(EXPECTED_STRATEGY_FAMILIES)
            ],
            "evidence_policy": {"actionable_long_family_count": 2},
            "stock_decisions": decisions,
            "right_side_candidates": [candidate],
            "right_side_summary": {
                "candidate_count": 1,
                "actionable_count": 0,
                "conditional_count": 0,
                "status_counts": {"blocked_exit_data": 1},
            },
        }

        validation = validate_strategy_lab_payload(payload, 1000)
        self.assertEqual(validation["strategy_lab_right_side_actionable_count"], 0)

        candidate["decision"] = "buy_on_confirmation"
        candidate["chase"] = "chase_allowed"
        candidate["execution_lane"] = "right_side"
        candidate["entry"] = {"range": [100.0, 102.0], "valid_bars": 1}
        candidate["exit"] = {"stop": 90.0, "targets": []}
        with self.assertRaisesRegex(RuntimeError, "invalid_right_side"):
            validate_strategy_lab_payload(payload, 1000)

    def test_unsafe_quarantined_strategy_decision_blocks_wide_export(self):
        decisions = [
            {
                "stock_id": f"{1000 + idx:04d}",
                "decision": "wait_for_signal",
                "is_active_signal": False,
                "entry": {"range": []},
                "exit": {"stop": None, "targets": []},
                "research_quality": {"status": "quarantined"},
                "market_view": {
                    "stance": "bearish",
                    "score": 0.0,
                    "coverage_ratio": 0.0,
                    "confidence": "low",
                    "quality_status": "quarantined",
                },
            }
            for idx in range(995)
        ]
        decisions[0]["decision"] = "buy_on_confirmation"
        decisions[0]["is_active_signal"] = True
        decisions[0]["entry"] = {"range": [10.0, 10.5]}
        payload = {
            "status": "ready",
            "families": [
                {"family": family, "metrics": {"sample_count": 40}}
                for family in EXPECTED_STRATEGY_FAMILIES
            ],
            "variants": [{"metrics": {"sample_count": 40}}] * 7,
            "stock_decisions": decisions,
        }

        with self.assertRaisesRegex(RuntimeError, "unsafe_quarantined"):
            validate_strategy_lab_payload(payload, 1000)

    def test_duplicate_or_insufficient_family_objects_do_not_satisfy_gate(self):
        payload = {
            "status": "ready",
            "families": [
                {"family": "breakout", "metrics": {"status": "ready", "sample_count": 100}},
                {"family": "boll", "metrics": {"status": "insufficient", "sample_count": 5}},
                {"family": "pullback", "metrics": {"status": "insufficient", "sample_count": 0}},
                {"family": "floor", "metrics": {"status": "insufficient", "sample_count": 0}},
            ],
            "variants": [
                {"family": "breakout", "metrics": {"sample_count": 100}}
                for _ in range(4)
            ],
            "decision_count": 950,
        }
        with self.assertRaisesRegex(RuntimeError, "missing_families"):
            validate_strategy_lab_payload(payload, 1000)

    def test_invalid_market_views_block_wide_export(self):
        payload = {
            "status": "ready",
            "families": [
                {"family": family, "metrics": {"sample_count": 40}}
                for family in EXPECTED_STRATEGY_FAMILIES
            ],
            "variants": [{"metrics": {"sample_count": 40}}] * 7,
            "stock_decisions": [
                {
                    "stock_id": f"{1000 + idx:04d}",
                    "market_view": {"stance": "neutral", "score": 0, "coverage_ratio": 0.5},
                }
                for idx in range(995)
            ],
        }
        with self.assertRaisesRegex(RuntimeError, "valid_market_views=0/995"):
            validate_strategy_lab_payload(payload, 1000)

    def test_duplicate_strategy_decisions_do_not_fake_market_coverage(self):
        payload = {
            "status": "ready",
            "families": [
                {"family": family, "metrics": {"sample_count": 40}}
                for family in EXPECTED_STRATEGY_FAMILIES
            ],
            "variants": [{"metrics": {"sample_count": 40}}] * 7,
            "stock_decisions": [
                {
                    "stock_id": "2330",
                    "market_view": {"stance": "bullish", "score": 20, "coverage_ratio": 0.5},
                }
                for _ in range(995)
            ],
        }
        with self.assertRaisesRegex(RuntimeError, "decisions=1/1000"):
            validate_strategy_lab_payload(payload, 1000)

    def test_small_fixture_does_not_block_on_strategy_lab_coverage(self):
        self.assertEqual(
            validate_strategy_lab_payload({}, 99),
            {"strategy_lab_status": "small_dataset"},
        )


if __name__ == "__main__":
    unittest.main()
