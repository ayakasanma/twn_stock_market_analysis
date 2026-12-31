from __future__ import annotations

from datetime import date, datetime
import math
import time
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.services.chip_strength import chip_strength_series, chip_strength_summary
from backend.services.derivatives_loader import derivative_snapshot
from backend.services.etf_holdings_loader import (
    empty_etf_exposure_payload,
    stock_etf_exposure,
)
from backend.services.institutional_behavior import chip_conclusion, institutional_behavior_summary
from backend.services.key_branch_analyzer import (
    _build_recent_battle,
    analyze_stock_key_branches,
    history_coverage,
)
from backend.services.kline_read import get_kline_series, get_stock_name
from backend.services.pattern_detector import detect_patterns
from backend.services.scheduled_refresh import taipei_today
from backend.services.sql_compat import table_columns
from backend.services.supply_chain_intelligence import SupplyChainExportCache, supply_chain_snapshot
from backend.services.valuation_engine import get_valuation
from backend.services.warrant_flow import warrant_flow_snapshot


def _as_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return datetime.strptime(str(value or "")[:10], "%Y-%m-%d").date()
    except Exception:
        return taipei_today()


def _parse_strict_iso_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if value is None or isinstance(value, (bytes, bytearray, bool)):
        return None
    raw_full = str(value).strip()
    if len(raw_full) < 10 or (len(raw_full) > 10 and raw_full[10] not in ("T", "t", " ")):
        return None
    raw = raw_full[:10]
    if raw[4] != "-" or raw[7] != "-":
        return None
    if not (
        raw[:4].isascii()
        and raw[:4].isdigit()
        and raw[5:7].isascii()
        and raw[5:7].isdigit()
        and raw[8:10].isascii()
        and raw[8:10].isdigit()
    ):
        return None
    try:
        return date.fromisoformat(raw)
    except (TypeError, ValueError, OverflowError):
        return None


def _resolve_valuation_as_of(
    db: Session,
    stock_id: str,
    fallback_as_of: date,
    *,
    export_context: dict[str, Any] | None = None,
) -> date:
    snap_as_of_map = (
        export_context.get("valuation_as_of_by_stock") if export_context else None
    )
    if isinstance(snap_as_of_map, dict):
        parsed = _parse_strict_iso_date(snap_as_of_map.get(stock_id))
        return parsed if parsed is not None else fallback_as_of
    if hasattr(db, "get_bind"):
        try:
            if "as_of" not in table_columns(db, "valuation_snapshot"):
                return fallback_as_of
        except Exception:
            try:
                db.rollback()
            except Exception:
                pass
            return fallback_as_of
    try:
        row = db.execute(
            text("SELECT as_of FROM valuation_snapshot WHERE stock_id = :sid"),
            {"sid": stock_id},
        ).fetchone()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
        return fallback_as_of
    if row and row[0] is not None:
        parsed = _parse_strict_iso_date(row[0])
        if parsed is not None:
            return parsed
    return fallback_as_of


def _resolve_branch_nature_cache(
    export_context: dict[str, Any] | None,
    as_of: date,
) -> dict[str, str | None] | None:
    if export_context is None:
        return None
    by_as_of = export_context.get("branch_nature_cache_by_as_of")
    if not isinstance(by_as_of, dict):
        return None
    as_of_key = as_of.isoformat()
    bucket = by_as_of.get(as_of_key)
    if bucket is not None:
        return bucket
    base_cache = export_context.get("branch_nature_base_cache")
    lock = export_context.get("branch_nature_cache_lock")
    if lock is not None:
        with lock:
            bucket = by_as_of.get(as_of_key)
            if bucket is None:
                bucket = dict(base_cache) if isinstance(base_cache, dict) else {}
                by_as_of[as_of_key] = bucket
            return bucket
    bucket = dict(base_cache) if isinstance(base_cache, dict) else {}
    by_as_of[as_of_key] = bucket
    return bucket


def build_signal_alignment(
    chip_summary: dict[str, Any] | None,
    key_branches: dict[str, Any] | None,
    strategy_decision: dict[str, Any] | None,
    valuation: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Reconcile Strategy Lab OHLCV view, 5–20d chip flow, and execution gate."""
    decision_obj = strategy_decision if isinstance(strategy_decision, dict) else {}
    mv = decision_obj.get("market_view") if isinstance(decision_obj.get("market_view"), dict) else {}
    quality_status = str(mv.get("quality_status") or "")
    mv_stance = str(mv.get("stance") or "")
    if quality_status == "quarantined":
        mv_direction = "quarantined"
    elif mv_stance == "bullish":
        mv_direction = "bullish"
    elif mv_stance == "bearish":
        mv_direction = "bearish"
    else:
        mv_direction = "neutral"

    mv_conviction = str(mv.get("conviction") or "").strip().lower()
    raw_mv_score = mv.get("score")
    mv_score_num: float | None = None
    if raw_mv_score is not None and not isinstance(raw_mv_score, bool):
        try:
            cand = float(raw_mv_score)
            if math.isfinite(cand):
                mv_score_num = cand
        except (TypeError, ValueError):
            pass
    is_low_conviction = (
        mv_conviction == "low"
        or (mv_score_num is not None and abs(mv_score_num) < 15.0)
    )

    chip_obj = chip_summary if isinstance(chip_summary, dict) else {}
    chip_level = str(chip_obj.get("level") or "neutral")
    if chip_level == "good":
        chip_direction = "bullish"
    elif chip_level == "bad":
        chip_direction = "bearish"
    else:
        chip_direction = "neutral"

    eff_decision = str(decision_obj.get("final_decision") or decision_obj.get("decision") or "")
    family = str(decision_obj.get("family") or "")
    is_active = decision_obj.get("is_active_signal")
    evidence_gate = decision_obj.get("evidence_gate") if isinstance(decision_obj.get("evidence_gate"), dict) else {}
    is_actionable_gate = evidence_gate.get("actionable") is True
    exit_alert = decision_obj.get("exit_alert") if isinstance(decision_obj.get("exit_alert"), dict) else {}
    exit_triggered = bool(exit_alert.get("triggered"))
    integrated = decision_obj.get("integrated") if isinstance(decision_obj.get("integrated"), dict) else {}
    risk_flags = [str(f) for f in (integrated.get("risk_flags") or []) if f]
    val_tier = str(
        integrated.get("valuation_tier")
        or ((valuation or {}).get("tier") if isinstance(valuation, dict) else "")
        or ""
    )

    blocker: str | None = None
    if quality_status == "quarantined":
        blocker = "資料品質隔離"
    elif exit_triggered:
        blocker = "主力與投信同步賣壓警戒"
    elif eff_decision == "avoid_or_reduce":
        blocker = "高檔量價轉弱出貨警示" if family == "distribution_warning" else "風險控管避開／減碼"
    elif eff_decision == "wait_chip_confirmation":
        blocker = "近期分點／集保確認未齊全"
    elif eff_decision == "wait_integrated_confirmation":
        blocker = risk_flags[0] if risk_flags else (f"估值為{val_tier}" if val_tier in {"昂貴", "瘋狂"} else "估值或綜合建倉評分未達門檻")
    elif eff_decision == "wait_backtest_evidence":
        blocker = "樣本外回測證據未達門檻"

    status = "neutral"
    severity = "none"
    conflict_code = "none"
    summary = "策略量價觀點與籌碼資金流未見明顯衝突。"

    if quality_status == "quarantined":
        status = "diverged"
        severity = "warning"
        conflict_code = "quarantined_data"
        summary = "資料品質異常已隔離，暫停量價方向與執行判讀；請勿單憑籌碼訊號操作。"
    elif exit_triggered and (
        chip_direction == "bullish"
        or mv_direction == "bullish"
        or eff_decision in {"buy_on_confirmation", "wait_pullback", "wait_entry_open"}
    ):
        status = "diverged"
        severity = "warning"
        conflict_code = "exit_alert_override"
        summary = "出場警戒優先：近 5 日主力與近 2 日投信同步達賣壓門檻，強制覆蓋偏多訊號，建議避開或減碼。"
    elif (
        eff_decision == "avoid_or_reduce"
        and family == "distribution_warning"
        and is_active is not False
        and chip_direction == "bullish"
    ):
        status = "diverged"
        severity = "warning"
        conflict_code = "distribution_candle_vs_chip"
        summary = "量價與籌碼分歧：5–20 日籌碼偏多，但當日觸發高檔量價轉弱出貨警示，以風險控管為優先。"
    elif eff_decision == "wait_chip_confirmation" and chip_direction == "bullish":
        status = "diverged"
        severity = "info"
        conflict_code = "chip_gate_mismatch"
        summary = "籌碼口徑差異：法人 5–20 日資金流偏多，但策略進場閘門另要求近期分點／有效集保同步確認，暫不提供進場價。"
    elif eff_decision == "wait_integrated_confirmation" and (
        chip_direction == "bullish" or mv_direction == "bullish"
    ):
        status = "diverged"
        severity = "info"
        conflict_code = "valuation_or_setup_veto"
        summary = "綜合條件攔截：技術訊號已觸發，但估值偏貴或綜合建倉評分未達門檻，暫緩提供進場價。"
    elif mv_direction == "bearish" and not is_low_conviction and chip_direction == "bullish":
        status = "diverged"
        severity = "info"
        conflict_code = "low_vol_vs_chip"
        summary = "方向分歧：5–20 日籌碼資金流偏多，但策略量價觀點（年度高點接近度＋下行波動防禦，不含籌碼）偏空；實務操作以執行閘門為準。"
    elif mv_direction == "bullish" and not is_low_conviction and chip_direction == "bearish":
        status = "diverged"
        severity = "info"
        conflict_code = "low_vol_vs_chip"
        summary = "方向分歧：策略量價防禦觀點偏多（波動較低），但近 5–20 日法人籌碼偏空調節，請留意資金流向。"
    elif (
        eff_decision in {"buy_on_confirmation", "wait_pullback", "wait_entry_open"}
        and is_actionable_gate
        and mv_direction == "bearish"
        and not is_low_conviction
    ):
        status = "diverged"
        severity = "info"
        conflict_code = "low_vol_vs_chip"
        summary = "訊號與大局分歧：單一家族條件已觸發，但個股量價防禦分數偏低；操作請嚴格依停損與執行條件控管。"
    elif mv_direction == "bullish" and not is_low_conviction and chip_direction == "bullish":
        status = "aligned_bullish"
        severity = "none"
        conflict_code = "none"
        summary = "策略量價防禦與 5–20 日籌碼資金流同向偏多。"
    elif mv_direction == "bearish" and not is_low_conviction and chip_direction == "bearish":
        status = "aligned_bearish"
        severity = "none"
        conflict_code = "none"
        summary = "策略量價防禦與 5–20 日籌碼資金流同向偏空。"

    battle_winner = (
        ((key_branches or {}).get("recent_battle") or {}).get("winner")
        if isinstance(key_branches, dict)
        else None
    )
    return {
        "status": status,
        "severity": severity,
        "conflict_code": conflict_code,
        "summary": summary,
        "axes": [
            {
                "axis": "strategy_view",
                "label": "策略量價防禦",
                "horizon": "5–20日",
                "direction": mv_direction,
            },
            {
                "axis": "chip_flow",
                "label": "籌碼資金流",
                "horizon": "5–20日",
                "direction": chip_direction,
                "battle_winner": battle_winner,
            },
            {
                "axis": "execution_gate",
                "label": "執行閘門",
                "horizon": "當日",
                "state": eff_decision or "none",
                "blocker": blocker,
            },
        ],
    }


def stock_analysis_payload(
    db: Session,
    stock_id: str,
    strategy_decision: dict[str, Any] | None = None,
    *,
    bars: list[dict[str, Any]] | None = None,
    supply_chain_export_cache: SupplyChainExportCache | None = None,
    export_context: dict[str, Any] | None = None,
    timings_out: dict[str, float] | None = None,
) -> dict[str, Any]:
    if bars is None:
        bars = get_kline_series(
            db,
            stock_id,
            limit=240,
            tf="D",
            is_global=False if export_context is not None else None,
            assume_schema_ready=export_context is not None,
        )
    else:
        bars = list(bars)[-240:]
    if not bars:
        # Zero-volume suspensions and non-positive placeholders are retained in
        # SQLite for audit, but they cannot become an analysis date. Let the
        # API/exporter report unavailable analysis instead of inventing today.
        raise ValueError(f"no valid positive OHLCV candle for {stock_id}")
    as_of = _as_date(bars[-1].get("date"))
    latest_close = float(bars[-1]["close"]) if bars[-1].get("close") is not None else None

    t0 = time.perf_counter() if timings_out is not None else 0.0
    patterns = detect_patterns(bars, tf="D", use_ai=False) if len(bars) >= 40 else {"tf": "D", "patterns": []}
    if timings_out is not None:
        t1 = time.perf_counter()
        timings_out["patterns"] = timings_out.get("patterns", 0.0) + (t1 - t0)
        t0 = t1

    chip = chip_strength_summary(db, stock_id, as_of)
    chip_series = chip_strength_series(db, stock_id, as_of, days=30)
    if timings_out is not None:
        t1 = time.perf_counter()
        timings_out["chip"] = timings_out.get("chip", 0.0) + (t1 - t0)
        t0 = t1

    if export_context is not None and "stock_names" in export_context:
        stock_name = export_context["stock_names"].get(stock_id)
    else:
        stock_name = get_stock_name(db, stock_id, assume_schema_ready=export_context is not None)

    if export_context is not None and "daily_chip_stock_ids" in export_context:
        has_chip_rows = stock_id in export_context["daily_chip_stock_ids"]
    else:
        has_chip_rows = (
            db.execute(
                text("SELECT 1 FROM daily_chip WHERE stock_id=:sid LIMIT 1"),
                {"sid": stock_id},
            ).fetchone()
            is not None
        )

    if has_chip_rows:
        branch_nature_cache = _resolve_branch_nature_cache(export_context, as_of)
        key_branches = analyze_stock_key_branches(
            db,
            stock_id=stock_id,
            as_of=as_of,
            lookback_days=180,
            fwd_days=(5, 10),
            limit=20,
            min_total_net_shares=1,
            nature_cache=branch_nature_cache,
            prefetched_bars=bars,
            prefetched_name=(
                stock_name if isinstance(stock_name, str) and stock_name != "" else None
            ),
        )
        key_branches["coverage"] = history_coverage(db, stock_id, lookback_days=180)
    else:
        key_branches = {
            "stock_id": stock_id,
            "name": stock_name,
            "as_of": str(as_of),
            "lookback_days": 180,
            "current_close": bars[-1].get("close") if bars else None,
            "branches_total": 0,
            "key_branch_count": 0,
            "next_day_flip_count": 0,
            "recent_buying": [],
            "recent_selling": [],
            "recent_battle": _build_recent_battle([], 0, 0),
            "branches": [],
            "note": "觀察區間內尚無個股分點歷史；背景排程會依成交活躍度漸進回補。",
            "coverage": {
                "stock_id": stock_id,
                "days": 0,
                "first": None,
                "last": None,
                "lookback_days": 180,
            },
        }
    if timings_out is not None:
        t1 = time.perf_counter()
        timings_out["key_branches"] = timings_out.get("key_branches", 0.0) + (t1 - t0)
        t0 = t1

    institutional = institutional_behavior_summary(db, stock_id, as_of, bars=bars)
    if timings_out is not None:
        t1 = time.perf_counter()
        timings_out["institutional"] = timings_out.get("institutional", 0.0) + (t1 - t0)
        t0 = t1

    valuation_export_cache = export_context.get("valuation_export_cache") if export_context else None
    valuation_as_of = _resolve_valuation_as_of(
        db,
        stock_id,
        as_of,
        export_context=export_context,
    )
    valuation_payload = get_valuation(
        db,
        stock_id,
        as_of=valuation_as_of,
        export_cache=valuation_export_cache,
    )
    if timings_out is not None:
        t1 = time.perf_counter()
        timings_out["valuation"] = timings_out.get("valuation", 0.0) + (t1 - t0)
        t0 = t1

    etf_preload = export_context.get("etf_exposure_by_stock") if export_context else None
    if etf_preload is not None:
        etf_payload = etf_preload.get(stock_id)
        if etf_payload is None:
            etf_payload = empty_etf_exposure_payload(stock_id)
    else:
        etf_payload = stock_etf_exposure(db, stock_id)

    derivatives_preload = export_context.get("derivatives_cache") if export_context else None
    warrant_preload = export_context.get("warrant_cache") if export_context else None
    chip_summary = chip_conclusion(chip, institutional, key_branches)
    signal_alignment = build_signal_alignment(
        chip_summary,
        key_branches,
        strategy_decision,
        valuation=valuation_payload,
    )

    payload = {
        "stock_id": stock_id,
        "name": stock_name,
        "as_of": str(as_of),
        "valuation": valuation_payload,
        "chip": chip,
        "chip_series": chip_series,
        "patterns": patterns,
        "key_branches": key_branches,
        "institutional": institutional,
        "chip_conclusion": chip_summary,
        "strategy_decision": strategy_decision,
        "signal_alignment": signal_alignment,
        "etf": etf_payload,
        "derivatives": derivative_snapshot(
            db,
            stock_id,
            close_override=latest_close,
            preload=derivatives_preload,
        ),
        "warrants": warrant_flow_snapshot(db, stock_id, preload=warrant_preload),
        "supply_chain": supply_chain_snapshot(
            db,
            stock_id,
            export_cache=supply_chain_export_cache,
        ),
    }
    if timings_out is not None:
        timings_out["other"] = timings_out.get("other", 0.0) + (time.perf_counter() - t0)
    return payload
