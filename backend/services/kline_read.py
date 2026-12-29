"""從 DB 讀取 K 線序列（供圖表與 AI），支援 D/W/M 時間框架聚合。"""
from __future__ import annotations

import math
from datetime import date, datetime, timedelta
from typing import Any, Literal, Optional

from sqlalchemy import inspect, select, text
from sqlalchemy.orm import Session

from backend.models import KLineTechnical, StockBasic

Timeframe = Literal["D", "W", "M"]

_INDICATOR_COLS = (
    "kd_k",
    "kd_d",
    "boll_upper",
    "boll_mid",
    "boll_lower",
    "ma20",
    "ma20_slope_pct",
)


def _is_bool_like(val: Any) -> bool:
    return isinstance(val, bool) or (
        type(val).__name__ == "bool" and getattr(type(val), "__module__", "") == "numpy"
    )


def _finite_float(val: Any) -> Optional[float]:
    if val is None or _is_bool_like(val):
        return None
    try:
        out = float(val)
    except (TypeError, ValueError, OverflowError):
        return None
    return out if math.isfinite(out) else None


def _pos_finite_float(val: Any) -> Optional[float]:
    out = _finite_float(val)
    if out is None or out <= 0.0:
        return None
    return out


def _valid_iso_date(raw: Any) -> Optional[date]:
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    if raw is None or isinstance(raw, (bytes, bytearray)):
        return None
    s = str(raw).strip()[:10]
    if len(s) != 10 or s[4] != "-" or s[7] != "-":
        return None
    try:
        return date.fromisoformat(s)
    except (TypeError, ValueError, OverflowError):
        return None


def _table_column_names(db: Session, table_name: str) -> set[str]:
    try:
        rows = db.execute(text(f"PRAGMA table_info({table_name})")).fetchall()
        return {str(r[1]) for r in rows if r and len(r) > 1 and r[1]}
    except Exception:
        return set()


def get_stock_name(
    db: Session,
    stock_id: str,
    *,
    assume_schema_ready: bool = False,
) -> Optional[str]:
    inspector = None if assume_schema_ready else inspect(db.get_bind())
    row = None
    if assume_schema_ready or inspector.has_table("stock_basic"):
        row = db.execute(
            select(StockBasic.name).where(StockBasic.stock_id == stock_id)
        ).scalar_one_or_none()
    if row:
        return str(row)
    if not assume_schema_ready and not inspector.has_table("global_indicator_kline"):
        return None
    global_row = db.execute(
        text(
            """
            SELECT name FROM global_indicator_kline
            WHERE symbol=:symbol AND name IS NOT NULL AND name!=''
            ORDER BY date DESC LIMIT 1
            """
        ),
        {"symbol": str(stock_id or "").strip().lower()},
    ).scalar_one_or_none()
    return str(global_row) if global_row else None


def get_kline_metadata(
    db: Session,
    stock_id: str,
    *,
    assume_schema_ready: bool = False,
) -> dict[str, Any]:
    """Return market metadata and whether the identifier is an overseas indicator."""
    inspector = None if assume_schema_ready else inspect(db.get_bind())
    local = None
    if assume_schema_ready or inspector.has_table("stock_basic"):
        local = db.execute(
            select(StockBasic.stock_id).where(StockBasic.stock_id == stock_id)
        ).scalar_one_or_none()
    if local:
        return {"is_global": False, "market": "TW", "currency": "TWD"}
    if not assume_schema_ready and not inspector.has_table("global_indicator_kline"):
        return {"is_global": False, "market": "", "currency": ""}
    row = db.execute(
        text(
            """
            SELECT market, currency FROM global_indicator_kline
            WHERE symbol=:symbol ORDER BY date DESC LIMIT 1
            """
        ),
        {"symbol": str(stock_id or "").strip().lower()},
    ).fetchone()
    if not row:
        return {"is_global": False, "market": "", "currency": ""}
    return {"is_global": True, "market": str(row[0] or "GLOBAL"), "currency": str(row[1] or "")}


def _to_daily_bars(
    db: Session,
    stock_id: str,
    start: Optional[date],
    end: Optional[date],
    limit: int,
) -> list[dict[str, Any]]:
    # Public market feeds occasionally emit a zero-volume placeholder row whose
    # OHLC fields are all NULL (for example, a suspended/no-quote session), or
    # corrupt text/infinity values. Filter them in SQL before applying LIMIT so
    # they neither consume the requested limit nor reach chart-pattern math.
    if limit <= 0:
        return []
    cols = _table_column_names(db, "kline_technical")
    if cols and not {"date", "stock_id", "open", "high", "low", "close", "volume"}.issubset(cols):
        return []
    ind_exprs = [col if (not cols or col in cols) else f"NULL AS {col}" for col in _INDICATOR_COLS]
    clauses = [
        "stock_id = :stock_id",
        "date IS NOT NULL",
        "typeof(date) = 'text'",
        "date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*'",
        "open IS NOT NULL AND typeof(open) IN ('integer', 'real') AND open > 0 AND open < 9e999",
        "high IS NOT NULL AND typeof(high) IN ('integer', 'real') AND high > 0 AND high < 9e999",
        "low IS NOT NULL AND typeof(low) IN ('integer', 'real') AND low > 0 AND low < 9e999",
        "close IS NOT NULL AND typeof(close) IN ('integer', 'real') AND close > 0 AND close < 9e999",
        "volume IS NOT NULL AND typeof(volume) IN ('integer', 'real') AND volume > 0 AND volume < 9e999",
    ]
    params: dict[str, Any] = {
        "stock_id": stock_id,
        "limit": max(1, min(int(limit), 5000)),
    }
    if start is not None:
        clauses.append("date >= :start")
        params["start"] = start.isoformat()
    if end is not None:
        clauses.append("date <= :end")
        params["end"] = end.isoformat()
    rows = db.execute(
        text(
            f"""
            SELECT date, open, high, low, close, volume, {', '.join(ind_exprs)}
            FROM kline_technical
            WHERE {' AND '.join(clauses)}
            ORDER BY date DESC
            LIMIT :limit
            """
        ),
        params,
    ).fetchall()
    rows.reverse()
    out: list[dict[str, Any]] = []
    for r in rows:
        d = _valid_iso_date(r[0])
        o = _pos_finite_float(r[1])
        h = _pos_finite_float(r[2])
        lo = _pos_finite_float(r[3])
        c = _pos_finite_float(r[4])
        v = _pos_finite_float(r[5])
        if d is None or o is None or h is None or lo is None or c is None or v is None:
            continue
        out.append(
            {
                "date": d.isoformat(),
                "open": o,
                "high": h,
                "low": lo,
                "close": c,
                "volume": int(v),
                "kd_k": _finite_float(r[6]),
                "kd_d": _finite_float(r[7]),
                "boll_upper": _finite_float(r[8]),
                "boll_mid": _finite_float(r[9]),
                "boll_lower": _finite_float(r[10]),
                "ma20": _finite_float(r[11]),
                "ma20_slope_pct": _finite_float(r[12]),
            }
        )
    return out


def _to_global_daily_bars(
    db: Session,
    stock_id: str,
    start: Optional[date],
    end: Optional[date],
    limit: int,
    *,
    assume_schema_ready: bool = False,
) -> list[dict[str, Any]]:
    if limit <= 0:
        return []
    if not assume_schema_ready and not inspect(db.get_bind()).has_table("global_indicator_kline"):
        return []
    clauses = [
        "symbol=:symbol",
        "date IS NOT NULL",
        "typeof(date) = 'text'",
        "date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*'",
        "open IS NOT NULL AND typeof(open) IN ('integer', 'real') AND open > 0 AND open < 9e999",
        "high IS NOT NULL AND typeof(high) IN ('integer', 'real') AND high > 0 AND high < 9e999",
        "low IS NOT NULL AND typeof(low) IN ('integer', 'real') AND low > 0 AND low < 9e999",
        "close IS NOT NULL AND typeof(close) IN ('integer', 'real') AND close > 0 AND close < 9e999",
        "volume IS NOT NULL AND typeof(volume) IN ('integer', 'real') AND volume > 0 AND volume < 9e999",
    ]
    params: dict[str, Any] = {
        "symbol": str(stock_id or "").strip().lower(),
        "limit": max(1, min(int(limit), 5000)),
    }
    if start is not None:
        clauses.append("date>=:start")
        params["start"] = start.isoformat()
    if end is not None:
        clauses.append("date<=:end")
        params["end"] = end.isoformat()
    rows = db.execute(
        text(
            f"""
            SELECT date, open, high, low, close, volume, ma20
            FROM global_indicator_kline
            WHERE {' AND '.join(clauses)}
            ORDER BY date DESC LIMIT :limit
            """
        ),
        params,
    ).fetchall()
    rows.reverse()
    out: list[dict[str, Any]] = []
    for row in rows:
        d = _valid_iso_date(row[0])
        o = _pos_finite_float(row[1])
        h = _pos_finite_float(row[2])
        lo = _pos_finite_float(row[3])
        c = _pos_finite_float(row[4])
        v = _pos_finite_float(row[5])
        if d is None or o is None or h is None or lo is None or c is None or v is None:
            continue
        out.append(
            {
                "date": d.isoformat(),
                "open": o,
                "high": h,
                "low": lo,
                "close": c,
                "volume": int(v),
                "kd_k": None,
                "kd_d": None,
                "boll_upper": None,
                "boll_mid": None,
                "boll_lower": None,
                "ma20": _finite_float(row[6]),
                "ma20_slope_pct": None,
            }
        )
    return out


def _bucket_key(d: date, tf: Timeframe) -> str:
    if tf == "W":
        iso = d.isocalendar()
        return f"{iso[0]}-W{iso[1]:02d}"
    if tf == "M":
        return f"{d.year}-M{d.month:02d}"
    return str(d)


def _bucket_end_date(d: date, tf: Timeframe) -> date:
    """回傳所屬週/月的最後一個「日曆」日，供顯示用。"""
    if tf == "W":
        # ISO 週一~週日；return the sunday
        days_ahead = 6 - d.weekday()  # Monday=0, Sunday=6
        return d + timedelta(days=days_ahead)
    if tf == "M":
        if d.month == 12:
            return date(d.year, 12, 31)
        return date(d.year, d.month + 1, 1) - timedelta(days=1)
    return d


def _aggregate(bars: list[dict[str, Any]], tf: Timeframe) -> list[dict[str, Any]]:
    """把日線聚合成週/月 K。輸入升序，輸出升序。"""
    if tf == "D" or not bars:
        return bars
    buckets: dict[str, list[dict[str, Any]]] = {}
    order: list[str] = []
    for b in bars:
        if not isinstance(b, dict):
            continue
        d = _valid_iso_date(b.get("date"))
        o = _pos_finite_float(b.get("open"))
        h = _pos_finite_float(b.get("high"))
        lo = _pos_finite_float(b.get("low"))
        c = _pos_finite_float(b.get("close"))
        if d is None or o is None or h is None or lo is None or c is None:
            continue
        raw_vol = _finite_float(b.get("volume"))
        if raw_vol is None or raw_vol < 0.0:
            vol_int = 0
        else:
            vol_int = int(raw_vol)
        clean_bar = {
            "date": d.isoformat(),
            "open": o,
            "high": h,
            "low": lo,
            "close": c,
            "volume": vol_int,
            "ma20": _finite_float(b.get("ma20")),
            "ma20_slope_pct": _finite_float(b.get("ma20_slope_pct")),
            "kd_k": _finite_float(b.get("kd_k")),
            "kd_d": _finite_float(b.get("kd_d")),
            "boll_upper": _finite_float(b.get("boll_upper")),
            "boll_mid": _finite_float(b.get("boll_mid")),
            "boll_lower": _finite_float(b.get("boll_lower")),
        }
        k = _bucket_key(d, tf)
        if k not in buckets:
            buckets[k] = []
            order.append(k)
        buckets[k].append(clean_bar)
    out: list[dict[str, Any]] = []
    for k in order:
        grp = buckets[k]
        if not grp:
            continue
        first, last = grp[0], grp[-1]
        # 使用最後一個交易日作為此週/月的代表日期（符合圖表顯示習慣）
        out.append(
            {
                "date": last["date"],
                "open": first["open"],
                "high": max(b["high"] for b in grp),
                "low": min(b["low"] for b in grp),
                "close": last["close"],
                "volume": sum(int(b["volume"]) for b in grp),
                # 技術指標聚合：取該段最後一根（因為原本是日線 20 日均線等）
                "ma20": last.get("ma20"),
                "ma20_slope_pct": last.get("ma20_slope_pct"),
                "kd_k": last.get("kd_k"),
                "kd_d": last.get("kd_d"),
                "boll_upper": last.get("boll_upper"),
                "boll_mid": last.get("boll_mid"),
                "boll_lower": last.get("boll_lower"),
                "bars": len(grp),
            }
        )
    return out


def aggregate_kline_bars(
    bars: list[dict[str, Any]],
    tf: Timeframe,
    *,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Aggregate an already-loaded daily series without another database read.

    The static exporter uses this to materialize D/W/M chart payloads from one
    daily query per symbol.  Keeping the aggregation here also guarantees that
    API and static bars follow the same calendar-bucket contract.
    """

    normalized_tf = str(tf or "D").upper()
    if normalized_tf not in ("D", "W", "M"):
        normalized_tf = "D"
    aggregated = _aggregate(list(bars), normalized_tf)  # type: ignore[arg-type]
    if limit is None:
        return aggregated
    normalized_limit = max(0, int(limit))
    return aggregated[-normalized_limit:] if normalized_limit else []


def get_kline_series(
    db: Session,
    stock_id: str,
    start: Optional[date] = None,
    end: Optional[date] = None,
    limit: int = 240,
    tf: Timeframe = "D",
    *,
    is_global: Optional[bool] = None,
    assume_schema_ready: bool = False,
) -> list[dict[str, Any]]:
    """讀取 K 線序列；tf=D/W/M 會聚合。
    當 tf 非 D 時，limit 代表「聚合後」的 bar 數，會自動拉更多日線來聚合。
    """
    tf = tf.upper()  # type: ignore[assignment]
    if tf not in ("D", "W", "M"):
        tf = "D"
    if limit is None or int(limit) <= 0:
        return []
    limit = int(limit)
    if is_global is None:
        metadata = get_kline_metadata(db, stock_id, assume_schema_ready=assume_schema_ready)
        use_global = bool(metadata["is_global"])
    else:
        use_global = bool(is_global)
    if use_global:
        daily_reader = lambda _db, _sid, _s, _e, _lim: _to_global_daily_bars(
            _db, _sid, _s, _e, _lim, assume_schema_ready=assume_schema_ready
        )
    else:
        daily_reader = _to_daily_bars
    if tf == "D":
        return daily_reader(db, stock_id, start, end, limit)
    # 週/月：拉足夠的日線資料 (weekly: 5x; monthly: 22x)
    multiplier = 6 if tf == "W" else 24
    raw_limit = min(5000, max(limit * multiplier, 100))
    bars = daily_reader(db, stock_id, start, end, raw_limit)
    agg = aggregate_kline_bars(bars, tf)
    # 取最後 limit 根
    return agg[-limit:] if limit > 0 else []
