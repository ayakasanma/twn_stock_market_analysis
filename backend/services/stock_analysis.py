from __future__ import annotations

from datetime import date, datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.services.chip_strength import chip_strength_series, chip_strength_summary
from backend.services.derivatives_loader import derivative_snapshot
from backend.services.etf_holdings_loader import stock_etf_exposure
from backend.services.institutional_behavior import chip_conclusion, institutional_behavior_summary
from backend.services.key_branch_analyzer import (
    _build_recent_battle,
    analyze_stock_key_branches,
    history_coverage,
)
from backend.services.kline_read import get_kline_series, get_stock_name
from backend.services.pattern_detector import detect_patterns
from backend.services.scheduled_refresh import taipei_today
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


def stock_analysis_payload(
    db: Session,
    stock_id: str,
    strategy_decision: dict[str, Any] | None = None,
    *,
    bars: list[dict[str, Any]] | None = None,
    supply_chain_export_cache: SupplyChainExportCache | None = None,
    export_context: dict[str, Any] | None = None,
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
    patterns = detect_patterns(bars, tf="D", use_ai=False) if len(bars) >= 40 else {"tf": "D", "patterns": []}
    chip = chip_strength_summary(db, stock_id, as_of)
    chip_series = chip_strength_series(db, stock_id, as_of, days=30)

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
        key_branches = analyze_stock_key_branches(
            db,
            stock_id=stock_id,
            as_of=as_of,
            lookback_days=180,
            fwd_days=(5, 10),
            limit=20,
            min_total_net_shares=1,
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
    institutional = institutional_behavior_summary(db, stock_id, as_of, bars=bars)

    etf_preload = export_context.get("etf_exposure_by_stock") if export_context else None
    if etf_preload is not None:
        etf_payload = etf_preload.get(stock_id) or {
            "stock_id": stock_id,
            "holder_count": 0,
            "items": [],
            "total_weight_pct": 0.0,
            "net_change_shares": 0,
            "buying_etf_count": 0,
            "selling_etf_count": 0,
            "signal": "insufficient_history",
            "top_holdings": [],
            "top_buying": [],
            "top_selling": [],
        }
    else:
        etf_payload = stock_etf_exposure(db, stock_id)

    derivatives_preload = export_context.get("derivatives_cache") if export_context else None
    warrant_preload = export_context.get("warrant_cache") if export_context else None

    return {
        "stock_id": stock_id,
        "name": stock_name,
        "as_of": str(as_of),
        "valuation": get_valuation(db, stock_id, as_of=as_of),
        "chip": chip,
        "chip_series": chip_series,
        "patterns": patterns,
        "key_branches": key_branches,
        "institutional": institutional,
        "chip_conclusion": chip_conclusion(chip, institutional, key_branches),
        "strategy_decision": strategy_decision,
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
