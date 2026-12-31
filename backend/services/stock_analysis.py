from __future__ import annotations

from datetime import date, datetime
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
    if timings_out is not None:
        timings_out["other"] = timings_out.get("other", 0.0) + (time.perf_counter() - t0)
    return payload
