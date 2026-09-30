"""Precomputed, explainable entry signals for watchlists and the static site."""
from __future__ import annotations

import json
import math
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.services.branch_classifier import key_branch_stocks
from backend.services.sql_compat import FOUR_DIGIT_STOCK_SQL
from backend.services.stock_theme import compose_hot_tags, infer_precise_group, normalize_industry
from backend.services.strategy_lab import right_side_execution_contract_valid


_VALUATION_SCORE = {
    "特價": 20.0,
    "便宜": 16.0,
    "合理": 8.0,
    "偏高": 1.0,
    "昂貴": -6.0,
    "瘋狂": -12.0,
}

_NON_ACTIONABLE_PRICE_DECISIONS = {
    "wait_entry_open",
    "avoid_or_reduce",
    "wait_backtest_evidence",
    "wait_chip_confirmation",
    "wait_right_side_confirmation",
    "wait_for_signal",
    "wait_integrated_confirmation",
}


def _to_date(value: Any) -> date | None:
    if isinstance(value, date):
        return value
    if value:
        try:
            return datetime.fromisoformat(str(value)[:10]).date()
        except ValueError:
            return None
    return None


def _latest_kline_date(db: Session) -> date | None:
    row = db.execute(text("SELECT MAX(date) FROM kline_technical")).fetchone()
    return _to_date(row[0] if row else None)


def _parse_tags(value: Any) -> list[str]:
    try:
        tags = json.loads(str(value or "[]"))
    except Exception:
        tags = []
    return [str(x).strip() for x in tags if str(x).strip()] if isinstance(tags, list) else []


def _entry_plan(close: float, ma20: float | None, score: float, day_chg: float | None) -> dict[str, Any]:
    pullback = 0.985
    if day_chg is not None and day_chg >= 4.5:
        pullback = 0.965
    elif ma20 and close > ma20 * 1.08:
        pullback = 0.970
    first = round(close * pullback, 2)
    second = round(close * min(pullback - 0.02, 0.99), 2)
    third = round(close * min(pullback - 0.04, 0.98), 2)
    stop = round(min(close * 0.94, ma20 * 0.97) if ma20 and ma20 > 0 else close * 0.94, 2)
    if score >= 74:
        weights = [30, 30, 40]
    elif score >= 62:
        weights = [25, 25, 50]
    else:
        weights = [15, 20, 65]
    return {
        "buy_range": [min(first, second), max(first, second)],
        "tranches": [
            {"label": "第一筆", "weight_pct": weights[0], "limit_price": first},
            {"label": "第二筆", "weight_pct": weights[1], "limit_price": second},
            {"label": "第三筆", "weight_pct": weights[2], "limit_price": third},
        ],
        "risk_stop": stop,
    }


def _apply_evidence_veto_to_plan(
    plan: dict[str, Any],
    exit_plan: dict[str, Any],
    decision: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Ensure a non-actionable decision cannot leak generic execution prices."""
    if decision not in _NON_ACTIONABLE_PRICE_DECISIONS:
        return plan, exit_plan
    return (
        {
            **plan,
            "buy_range": [],
            "tranches": [],
            "risk_stop": None,
            "order_type": None,
            "trigger_price": None,
            "chase_cap": None,
            "valid_bars": 0,
        },
        {
            "stop": None,
            "targets": [],
            "time_stop_days": None,
            "trailing_stop_pct": None,
            "policy": None,
        },
    )


def _clear_right_side_execution(decision: dict[str, Any]) -> None:
    """Remove every nested execution surface while retaining diagnostic context."""
    decision["chase"] = "do_not_chase"
    if decision.get("execution_lane") == "right_side":
        decision["execution_lane"] = "confirmation"
    right_side = decision.get("right_side")
    if not isinstance(right_side, dict):
        return
    decision["right_side"] = {
        **right_side,
        "status": "watch",
        "trigger_price": None,
        "chase_cap": None,
        "stop": None,
        "stop_pct": None,
        "entry_policy": None,
        "market_regime_multiplier": None,
        "chip_position_multiplier": None,
        "effective_position_multiplier": None,
        "max_position_pct": None,
        "effective_max_position_pct": None,
        "starter_pct_of_planned_position": None,
        "suggested_initial_position_pct": None,
    }


def _right_side_execution_is_valid(
    decision: dict[str, Any] | None,
    *,
    expected_as_of: date | str | None = None,
) -> bool:
    """Validate the canonical right-side execution contract fail closed."""
    return right_side_execution_contract_valid(
        decision,
        expected_as_of=expected_as_of,
    )


def _right_side_position_context(
    decision: dict[str, Any] | None,
    valuation_tier: str | None,
    *,
    executable: bool,
) -> dict[str, float] | None:
    """Return one canonical, valuation-adjusted right-side position contract."""
    if not executable or not _right_side_execution_is_valid(decision):
        return None
    right_side = decision.get("right_side") or {}
    try:
        base_max = float(right_side.get("max_position_pct"))
        canonical_multiplier = float(right_side.get("effective_position_multiplier"))
        canonical_max = float(right_side.get("effective_max_position_pct"))
        canonical_initial = float(right_side.get("suggested_initial_position_pct"))
    except (TypeError, ValueError):
        return None
    valuation_multiplier = 0.65 if valuation_tier in {"昂貴", "瘋狂"} else 1.0
    return {
        "base_max_position_pct": round(base_max, 3),
        "canonical_position_multiplier": round(canonical_multiplier, 6),
        "valuation_position_multiplier": valuation_multiplier,
        "effective_position_multiplier": round(canonical_multiplier * valuation_multiplier, 6),
        "effective_max_position_pct": round(canonical_max * valuation_multiplier, 3),
        "suggested_initial_position_pct": round(canonical_initial * valuation_multiplier, 3),
    }


def build_entry_signals(
    db: Session,
    *,
    stock_ids: list[str] | None = None,
    as_of: date | None = None,
    limit: int = 5000,
    strategy_decisions: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Score entries with valuation, price location, chips and branch coverage.

    A missing branch history is disclosed rather than treated as a failing score,
    so a static watchlist remains useful while the scheduled backfill grows.
    """
    as_of = as_of or _latest_kline_date(db) or date.today()
    requested = list(dict.fromkeys(str(x).strip() for x in (stock_ids or []) if str(x).strip()))
    if requested:
        placeholders = ",".join(f":sid{i}" for i in range(len(requested)))
        base_rows = db.execute(
            text(
                f"""
                SELECT stock_id, name, industry FROM stock_basic
                WHERE stock_id IN ({placeholders})
                """
            ),
            {f"sid{i}": sid for i, sid in enumerate(requested)},
        ).fetchall()
    else:
        base_rows = db.execute(
            text(
                f"""
                SELECT stock_id, name, industry FROM stock_basic
                WHERE {FOUR_DIGIT_STOCK_SQL}
                ORDER BY stock_id
                """
            )
        ).fetchall()
    stock_map = {
        str(r[0]): {"name": str(r[1] or ""), "industry": normalize_industry(str(r[2] or "未知"))}
        for r in base_rows
        if r and r[0]
    }
    ids = list(stock_map)
    if not ids:
        return {"as_of": str(as_of), "count": 0, "items": []}

    start = as_of - timedelta(days=70)
    k_rows = db.execute(
        text(
            """
            SELECT date, stock_id, close, volume, ma20, ma20_slope_pct
            FROM kline_technical
            WHERE date >= :start AND date <= :as_of
            ORDER BY stock_id, date
            """
        ),
        {"start": str(start), "as_of": str(as_of)},
    ).fetchall()
    kline_map: dict[str, list[dict[str, Any]]] = defaultdict(list)
    allowed = set(ids)
    for row in k_rows:
        sid = str(row[1])
        if sid not in allowed or row[2] is None:
            continue
        kline_map[sid].append(
            {
                "date": str(row[0]),
                "close": float(row[2]),
                "volume": int(row[3] or 0),
                "ma20": float(row[4]) if row[4] is not None else None,
                "ma20_slope_pct": float(row[5]) if row[5] is not None else None,
            }
        )

    theme_rows = db.execute(
        text("SELECT stock_id, precise_group, hot_tags FROM stock_theme_cache")
    ).fetchall()
    theme_map = {
        str(r[0]): {"precise_group": str(r[1] or ""), "hot_tags": _parse_tags(r[2])}
        for r in theme_rows
        if r and r[0]
    }
    valuation_rows = db.execute(text("SELECT * FROM valuation_snapshot")).fetchall()
    valuation_map = {str(r._mapping["stock_id"]): dict(r._mapping) for r in valuation_rows}

    inst_rows = db.execute(
        text(
            """
            SELECT stock_id, SUM(buy) - SUM(sell) AS net
            FROM institutional_daily
            WHERE date > :start AND date <= :as_of
            GROUP BY stock_id
            """
        ),
        {"start": str(as_of - timedelta(days=8)), "as_of": str(as_of)},
    ).fetchall()
    # institutional_daily is stored in shares; decision payloads use board lots.
    institution_map = {str(r[0]): float(r[1] or 0) / 1000.0 for r in inst_rows}

    etf_rows = db.execute(
        text(
            """
            SELECT stock_id, COUNT(DISTINCT etf_id)
            FROM etf_holdings
            WHERE date = (SELECT MAX(date) FROM etf_holdings)
            GROUP BY stock_id
            """
        )
    ).fetchall()
    etf_map = {str(r[0]): int(r[1] or 0) for r in etf_rows}

    branch_days_rows = db.execute(
        text(
            """
            SELECT stock_id, COUNT(DISTINCT date)
            FROM daily_chip
            WHERE date >= :start AND date <= :as_of
            GROUP BY stock_id
            """
        ),
        {"start": str(as_of - timedelta(days=90)), "as_of": str(as_of)},
    ).fetchall()
    branch_days = {str(r[0]): int(r[1] or 0) for r in branch_days_rows}
    try:
        branch_map = {
            str(row["stock_id"]): row
            for row in key_branch_stocks(db, as_of, lookback=10, min_total_net=50, min_concentration=0.25, limit=5000)
        }
    except Exception:
        branch_map = {}

    out: list[dict[str, Any]] = []
    for sid in ids:
        bars = kline_map.get(sid) or []
        if len(bars) < 2:
            continue
        last = bars[-1]
        close = float(last["close"])
        previous = float(bars[-2]["close"])
        day_chg = (close / previous - 1.0) * 100.0 if previous > 0 else None
        ma20 = last.get("ma20")
        if ma20 is None and len(bars) >= 20:
            ma20 = sum(float(x["close"]) for x in bars[-20:]) / 20.0
        ma_gap = (close / ma20 - 1.0) * 100.0 if ma20 and ma20 > 0 else None
        prev_volumes = [int(x.get("volume") or 0) for x in bars[-21:-1] if int(x.get("volume") or 0) > 0]
        avg_volume = sum(prev_volumes) / len(prev_volumes) if prev_volumes else None
        volume_ratio = (int(last.get("volume") or 0) / avg_volume) if avg_volume else None

        technical_score = 0.0
        reasons: list[str] = []
        risks: list[str] = []
        if ma_gap is not None:
            if -3.0 <= ma_gap <= 4.0:
                technical_score += 14.0
                reasons.append(f"價格接近 MA20（{ma_gap:+.1f}%）")
            elif -7.0 <= ma_gap < -3.0:
                technical_score += 7.0
            elif 4.0 < ma_gap <= 8.0:
                technical_score += 6.0
            elif ma_gap > 8.0:
                technical_score -= 7.0
                risks.append("MA20 乖離過大")
            else:
                technical_score -= 4.0
                risks.append("價格仍低於 MA20，等待止跌")
        else:
            risks.append("MA20 資料不足")
        if (last.get("ma20_slope_pct") or 0) > 0:
            technical_score += 4.0
        elif ma20 and close < ma20:
            technical_score -= 2.0
        if day_chg is not None:
            if -3.0 <= day_chg <= 2.5:
                technical_score += 5.0
            elif day_chg >= 4.5:
                technical_score -= 7.0
                risks.append("當日長紅，避免追價")
            elif day_chg <= -6.0:
                technical_score -= 5.0
                risks.append("當日重挫，等待止跌確認")
        if volume_ratio is not None:
            if 0.8 <= volume_ratio <= 2.5:
                technical_score += 4.0
            elif volume_ratio > 3.0:
                technical_score -= 3.0
                risks.append("量能異常放大")
            elif volume_ratio < 0.4:
                technical_score -= 2.0
                risks.append("量能偏低")

        valuation = valuation_map.get(sid, {})
        tier = str(valuation.get("tier") or "未知")
        valuation_score = _VALUATION_SCORE.get(tier, 0.0)
        if tier in {"特價", "便宜"}:
            reasons.append(f"前瞻估值為{tier}")
        elif tier in {"昂貴", "瘋狂"}:
            risks.append(f"前瞻估值為{tier}")
        if valuation.get("status") not in {"ok_own_pe", "ok_peer_pe", "ok_peer_ps"}:
            risks.append("估值資料尚未完整")

        chip_score = 0.0
        inst_net = institution_map.get(sid, 0.0)
        if inst_net > 0:
            chip_score += 6.0
            reasons.append("近 8 日法人淨買")
        elif inst_net < 0:
            chip_score -= 6.0
            risks.append("近 8 日法人偏賣")
        etf_count = etf_map.get(sid, 0)
        if etf_count:
            chip_score += min(3.0, float(etf_count))

        branch = branch_map.get(sid)
        branch_score = 0.0
        coverage_days = branch_days.get(sid, 0)
        if branch:
            branch_score += min(18.0, float(branch.get("key_score") or 0.0) * 0.20)
            if branch.get("next_day_risk"):
                branch_score -= 8.0
                risks.append("主導分點偏隔日沖")
            else:
                reasons.append("關鍵分點未由隔日沖主導")
        if coverage_days < 10:
            risks.append("分點歷史仍在累積")

        setup_score = round(max(0.0, min(100.0, 45.0 + technical_score + valuation_score + chip_score + branch_score)), 2)
        if setup_score >= 74 and tier in {"特價", "便宜", "合理"}:
            action = "分三批建倉"
        elif setup_score >= 62:
            action = "分兩批建倉"
        elif setup_score >= 52:
            action = "少量試單"
        else:
            action = "等待回檔／確認"

        meta = stock_map[sid]
        theme = theme_map.get(sid, {})
        precise_group = theme.get("precise_group") or infer_precise_group(sid, meta["industry"], meta["name"])
        tags = theme.get("hot_tags") or compose_hot_tags(
            stock_id=sid,
            stock_name=meta["name"],
            industry=meta["industry"],
            precise_group=precise_group,
            tech_breakout_ok=setup_score >= 62,
        )
        plan = _entry_plan(close, ma20, setup_score, day_chg)
        validation = (strategy_decisions or {}).get(sid)
        validation_lane = ""
        chase_veto = any("追價" in flag or "乖離" in flag for flag in risks)
        chase = "do_not_chase" if chase_veto else "pullback_only"
        exit_plan: dict[str, Any] = {
            "stop": plan["risk_stop"],
            "targets": [],
            "time_stop_days": None,
            "policy": None,
        }
        if validation:
            validation_lane = str(validation.get("execution_lane") or "")
            chase = str(validation.get("chase") or chase)
            validated_entry_plan = validation.get("entry") or {}
            validated_entry = validated_entry_plan.get("range") or []
            validated_exit = validation.get("exit") or {}
            if len(validated_entry) == 2:
                plan["buy_range"] = validated_entry
                if validation_lane == "right_side":
                    right_side = validation.get("right_side") or {}
                    plan.update(
                        {
                            "tranches": [],
                            "order_type": "next_session_stop_limit",
                            "trigger_price": right_side.get("trigger_price", validated_entry[0]),
                            "chase_cap": right_side.get("chase_cap", validated_entry[1]),
                            "valid_bars": int(validated_entry_plan.get("valid_bars") or 1),
                        }
                    )
            if validated_exit.get("stop") is not None:
                plan["risk_stop"] = validated_exit.get("stop")
            exit_plan = {
                "stop": validated_exit.get("stop"),
                "targets": validated_exit.get("targets") or [],
                "time_stop_days": validated_exit.get("time_stop_days"),
                "trailing_stop_pct": validated_exit.get("trailing_stop_pct"),
                "policy": validated_exit.get("policy"),
            }
            validation_decision = str(validation.get("decision") or "")
            plan, exit_plan = _apply_evidence_veto_to_plan(
                plan,
                exit_plan,
                validation_decision,
            )
            action = {
                "buy_on_confirmation": "確認後分批建倉",
                "wait_pullback": "等待回檔",
                "wait_entry_open": "等待隔日開盤確認",
                "wait_chip_confirmation": "等待籌碼確認",
                "wait_right_side_confirmation": "等待右側價格確認",
                "wait_backtest_evidence": "固定規則時間切分證據不支持進場",
                "avoid_or_reduce": "避開／減碼",
                "wait_for_signal": "等待策略觸發",
            }.get(validation_decision, action)
            exit_alert_triggered = bool((validation.get("exit_alert") or {}).get("triggered"))
            if exit_alert_triggered:
                action = "避開／減碼"
                chase = "do_not_chase"
                risks.append("近 5 日分點主力與近 2 日投信同步轉賣")
                plan, exit_plan = _apply_evidence_veto_to_plan(
                    plan,
                    exit_plan,
                    "avoid_or_reduce",
                )
            if not exit_alert_triggered and validation_decision == "buy_on_confirmation":
                integrated_blockers = []
                # The generic setup score is intentionally pullback-oriented
                # (valuation, MA20 location, ETF and branch coverage).  A
                # right-side plan has already passed its own stricter temporal,
                # trend, relative-strength, volume, chip, exit-data, stop-limit
                # and hard-cap contract, so reusing the pullback cutoff here
                # would double-veto the exact momentum trades this lane exists
                # to surface.  Keep the score visible, but do not block that
                # independently validated execution lane with it.
                if setup_score < 62 and validation_lane != "right_side":
                    integrated_blockers.append("綜合建倉分數尚未達 62")
                # A pre-validated stop-limit right-side lane already has a hard
                # chase cap and smaller position budget. Valuation still lowers
                # its score/size but is not, by itself, a technical momentum
                # veto. Pullback/breakout plans retain the conservative block.
                if tier in {"昂貴", "瘋狂"} and validation_lane != "right_side":
                    integrated_blockers.append(f"估值為{tier}")
                if integrated_blockers:
                    action = "等待綜合條件確認"
                    chase = "pullback_only"
                    risks.extend(integrated_blockers)
                    plan, exit_plan = _apply_evidence_veto_to_plan(
                        plan,
                        exit_plan,
                        "wait_integrated_confirmation",
                    )
            if chase_veto and validation_lane != "right_side":
                chase = "do_not_chase"
            if (
                validation_decision == "buy_on_confirmation"
                and validation_lane == "right_side"
                and not _right_side_execution_is_valid(validation, expected_as_of=as_of)
            ):
                action = "等待綜合條件確認"
                chase = "do_not_chase"
                risks.append("右側價格、停損、證據或部位硬上限契約不完整")
                plan, exit_plan = _apply_evidence_veto_to_plan(
                    plan,
                    exit_plan,
                    "wait_integrated_confirmation",
                )
        executable_right_side = bool(
            validation
            and validation_lane == "right_side"
            and str(validation.get("decision") or "") == "buy_on_confirmation"
            and action == "確認後分批建倉"
            and chase == "chase_allowed"
            and len(plan.get("buy_range") or []) == 2
            and plan.get("risk_stop") is not None
        )
        position_plan = _right_side_position_context(
            validation,
            tier,
            executable=executable_right_side,
        )
        out.append(
            {
                "stock_id": sid,
                "name": meta["name"],
                "industry": meta["industry"],
                "precise_group": precise_group,
                "hot_tags": tags,
                "as_of": last["date"],
                "close": close,
                "ma20": round(ma20, 2) if ma20 is not None else None,
                "ma20_gap_pct": round(ma_gap, 2) if ma_gap is not None else None,
                "day_chg_pct": round(day_chg, 2) if day_chg is not None else None,
                "volume_ratio": round(volume_ratio, 2) if volume_ratio is not None else None,
                "valuation_tier": tier,
                "cycle_tier": valuation.get("cycle_tier"),
                "forecast_eps": valuation.get("forecast_eps"),
                "forecast_high_eps": valuation.get("forecast_high_eps"),
                "forecast_confidence": valuation.get("forecast_confidence"),
                "setup_score": setup_score,
                "action": action,
                "chase": chase,
                "score_breakdown": {
                    "valuation": round(valuation_score, 1),
                    "technical": round(technical_score, 1),
                    "chips": round(chip_score, 1),
                    "branch": round(branch_score, 1),
                },
                "entry_plan": plan,
                "position_plan": position_plan,
                "suggest_buy_range": plan["buy_range"],
                "suggest_stop_loss": plan["risk_stop"],
                "exit_plan": exit_plan,
                "strategy_validation": validation,
                "institutional_net_8d": round(inst_net, 0),
                "etf_holders": etf_count,
                "branch_coverage_days": coverage_days,
                "key_branch": branch,
                "reasons": list(dict.fromkeys(reasons))[:4],
                "risk_flags": list(dict.fromkeys(risks))[:4],
            }
        )

    out.sort(key=lambda x: (x["setup_score"], x["valuation_tier"] in {"特價", "便宜"}), reverse=True)
    return {
        "as_of": str(as_of),
        "count": len(out[: max(1, min(limit, 5000))]),
        "model": "valuation+price-location+chips+branch+walk-forward-v3",
        "items": out[: max(1, min(limit, 5000))],
    }


def integrate_strategy_decision(
    decision: dict[str, Any] | None,
    entry_signal: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Attach the valuation/chip/price-location verdict to a technical decision."""
    if not decision:
        return None
    merged = dict(decision)
    if not entry_signal:
        raw_decision = str(merged.get("decision") or "")
        merged["final_decision"] = (
            raw_decision
            if raw_decision in _NON_ACTIONABLE_PRICE_DECISIONS | {"avoid_or_reduce"}
            else "wait_integrated_confirmation"
        )
        merged["entry"] = {
            **(merged.get("entry") or {}),
            "range": [],
            "valid_bars": 0,
            "trigger": None,
            "order_type": None,
            "trigger_price": None,
            "chase_cap": None,
        }
        merged["exit"] = {
            **(merged.get("exit") or {}),
            "stop": None,
            "targets": [],
            "time_stop_days": None,
            "trailing_stop_pct": None,
            "policy": None,
        }
        merged["risk_reward"] = None
        _clear_right_side_execution(merged)
        merged.pop("integrated", None)
        return merged
    raw_decision = str(merged.get("decision") or "")
    action = str(entry_signal.get("action") or "")
    if raw_decision == "avoid_or_reduce" or action == "避開／減碼":
        final_decision = "avoid_or_reduce"
    elif raw_decision == "wait_for_signal":
        final_decision = "wait_for_signal"
    elif raw_decision == "wait_chip_confirmation":
        final_decision = "wait_chip_confirmation"
    elif raw_decision == "wait_right_side_confirmation":
        final_decision = "wait_right_side_confirmation"
    elif raw_decision == "wait_backtest_evidence":
        final_decision = "wait_backtest_evidence"
    elif raw_decision == "wait_entry_open":
        final_decision = "wait_entry_open"
    elif (
        raw_decision == "buy_on_confirmation"
        and action == "確認後分批建倉"
        and (
            merged.get("execution_lane") != "right_side"
            or _right_side_execution_is_valid(
                merged,
                expected_as_of=entry_signal.get("as_of"),
            )
        )
    ):
        final_decision = "buy_on_confirmation"
    elif raw_decision == "wait_pullback" and action == "等待回檔":
        final_decision = "wait_pullback"
    else:
        final_decision = "wait_integrated_confirmation"
    merged["final_decision"] = final_decision
    if final_decision not in {"buy_on_confirmation", "wait_pullback"}:
        merged["entry"] = {
            **(merged.get("entry") or {}),
            "range": [],
            "valid_bars": 0,
            "trigger": None,
            "order_type": None,
            "trigger_price": None,
            "chase_cap": None,
        }
        merged["exit"] = {
            **(merged.get("exit") or {}),
            "stop": None,
            "targets": [],
            "time_stop_days": None,
            "trailing_stop_pct": None,
            "policy": None,
        }
        merged["risk_reward"] = None
        _clear_right_side_execution(merged)
    executable_right_side = final_decision == "buy_on_confirmation" and merged.get("execution_lane") == "right_side"
    position_context = _right_side_position_context(
        merged,
        entry_signal.get("valuation_tier"),
        executable=executable_right_side,
    )
    executable_price_plan = final_decision in {"buy_on_confirmation", "wait_pullback"}
    integrated_action = action
    if not executable_price_plan and action in {"確認後分批建倉", "等待回檔"}:
        integrated_action = "等待綜合條件確認"
    merged["integrated"] = {
        "action": integrated_action,
        "chase": entry_signal.get("chase") if executable_price_plan else "do_not_chase",
        "setup_score": entry_signal.get("setup_score"),
        "valuation_tier": entry_signal.get("valuation_tier"),
        "score_breakdown": entry_signal.get("score_breakdown") or {},
        "risk_flags": entry_signal.get("risk_flags") or [],
        "reasons": entry_signal.get("reasons") or [],
        "execution_lane": merged.get("execution_lane"),
        "right_side": merged.get("right_side"),
        "valuation_position_multiplier": (
            position_context.get("valuation_position_multiplier") if position_context else None
        ),
        "effective_position_multiplier": (
            position_context.get("effective_position_multiplier") if position_context else None
        ),
        "effective_max_position_pct": (
            position_context.get("effective_max_position_pct") if position_context else None
        ),
        "suggested_initial_position_pct": (
            position_context.get("suggested_initial_position_pct") if position_context else None
        ),
    }
    return merged
