from __future__ import annotations

from datetime import date, datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.services.chip_strength import chip_strength_series, chip_strength_summary
from backend.services.derivatives_loader import derivative_snapshot
from backend.services.etf_holdings_loader import stock_etf_exposure
from backend.services.institutional_behavior import chip_conclusion, institutional_behavior_summary
from backend.services.key_branch_analyzer import analyze_stock_key_branches, history_coverage
from backend.services.kline_read import get_kline_series, get_stock_name
from backend.services.pattern_detector import detect_patterns
from backend.services.valuation_engine import get_valuation
from backend.services.warrant_flow import warrant_flow_snapshot
from backend.services.supply_chain_intelligence import SupplyChainExportCache, supply_chain_snapshot


def _as_date(value: Any) -> date:
    if isinstance(value, date):
        return value
    try:
        return datetime.strptime(str(value or "")[:10], "%Y-%m-%d").date()
    except Exception:
        return date.today()


def stock_analysis_payload(
    db: Session,
    stock_id: str,
    strategy_decision: dict[str, Any] | None = None,
    *,
    bars: list[dict[str, Any]] | None = None,
    supply_chain_export_cache: SupplyChainExportCache | None = None,
) -> dict[str, Any]:
    if bars is None:
        bars = get_kline_series(db, stock_id, limit=240, tf="D")
    else:
        bars = list(bars)[-240:]
    if not bars:
        # Zero-volume suspensions and non-positive placeholders are retained in
        # SQLite for audit, but they cannot become an analysis date. Let the
        # API/exporter report unavailable analysis instead of inventing today.
        raise ValueError(f"no valid positive OHLCV candle for {stock_id}")
    as_of = _as_date(bars[-1].get("date"))
    patterns = detect_patterns(bars, tf="D", use_ai=False) if len(bars) >= 40 else {"tf": "D", "patterns": []}
    chip = chip_strength_summary(db, stock_id, as_of)
    chip_series = chip_strength_series(db, stock_id, as_of, days=30)

    chip_count_row = db.execute(
        text("SELECT COUNT(*) FROM daily_chip WHERE stock_id=:sid"),
        {"sid": stock_id},
    ).fetchone()
    chip_rows = int(chip_count_row[0] or 0) if chip_count_row else 0
    if chip_rows:
        key_branches = analyze_stock_key_branches(
            db,
            stock_id=stock_id,
            as_of=as_of,
            lookback_days=180,
            fwd_days=(5, 10),
            limit=12,
            min_total_net_shares=1,
        )
    else:
        key_branches = {
            "stock_id": stock_id,
            "name": get_stock_name(db, stock_id),
            "as_of": str(as_of),
            "lookback_days": 180,
            "current_close": bars[-1].get("close") if bars else None,
            "branches_total": 0,
            "key_branch_count": 0,
            "next_day_flip_count": 0,
            "branches": [],
            "note": "觀察區間內尚無個股分點歷史；背景排程會依成交活躍度漸進回補。",
        }
    key_branches["coverage"] = history_coverage(db, stock_id, lookback_days=180)
    institutional = institutional_behavior_summary(db, stock_id, as_of)

    return {
        "stock_id": stock_id,
        "name": get_stock_name(db, stock_id),
        "as_of": str(as_of),
        "valuation": get_valuation(db, stock_id, as_of=as_of),
        "chip": chip,
        "chip_series": chip_series,
        "patterns": patterns,
        "key_branches": key_branches,
        "institutional": institutional,
        "chip_conclusion": chip_conclusion(chip, institutional, key_branches),
        "strategy_decision": strategy_decision,
        "etf": stock_etf_exposure(db, stock_id),
        "derivatives": derivative_snapshot(db, stock_id),
        "warrants": warrant_flow_snapshot(db, stock_id),
        "supply_chain": supply_chain_snapshot(
            db,
            stock_id,
            export_cache=supply_chain_export_cache,
        ),
    }
