"""從 DB 讀取 K 線序列（供圖表與 AI），支援 D/W/M 時間框架聚合。"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Literal, Optional

from sqlalchemy import inspect, select, text
from sqlalchemy.orm import Session

from backend.models import KLineTechnical, StockBasic

Timeframe = Literal["D", "W", "M"]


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
    # OHLC fields are all NULL (for example, a suspended/no-quote session). Such
    # rows are not candles and must not consume the requested limit or reach
    # chart-pattern arithmetic. Use a column-tuple projection instead of full
    # ORM entity hydration to avoid identity-map bloat on full-market exports.
    stmt = select(
        KLineTechnical.date,
        KLineTechnical.open,
        KLineTechnical.high,
        KLineTechnical.low,
        KLineTechnical.close,
        KLineTechnical.volume,
        KLineTechnical.kd_k,
        KLineTechnical.kd_d,
        KLineTechnical.boll_upper,
        KLineTechnical.boll_mid,
        KLineTechnical.boll_lower,
        KLineTechnical.ma20,
        KLineTechnical.ma20_slope_pct,
    ).where(
        KLineTechnical.stock_id == stock_id,
        KLineTechnical.open.is_not(None),
        KLineTechnical.high.is_not(None),
        KLineTechnical.low.is_not(None),
        KLineTechnical.close.is_not(None),
        KLineTechnical.volume.is_not(None),
        KLineTechnical.open > 0,
        KLineTechnical.high > 0,
        KLineTechnical.low > 0,
        KLineTechnical.close > 0,
        KLineTechnical.volume > 0,
    )
    if start is not None:
        stmt = stmt.where(KLineTechnical.date >= start)
    if end is not None:
        stmt = stmt.where(KLineTechnical.date <= end)
    stmt = stmt.order_by(KLineTechnical.date.desc()).limit(max(1, min(limit, 5000)))
    rows = db.execute(stmt).fetchall()
    rows.reverse()
    return [
        {
            "date": str(r[0]),
            "open": r[1],
            "high": r[2],
            "low": r[3],
            "close": r[4],
            "volume": int(r[5] or 0),
            "kd_k": r[6],
            "kd_d": r[7],
            "boll_upper": r[8],
            "boll_mid": r[9],
            "boll_lower": r[10],
            "ma20": r[11],
            "ma20_slope_pct": r[12],
        }
        for r in rows
    ]


def _to_global_daily_bars(
    db: Session,
    stock_id: str,
    start: Optional[date],
    end: Optional[date],
    limit: int,
    *,
    assume_schema_ready: bool = False,
) -> list[dict[str, Any]]:
    if not assume_schema_ready and not inspect(db.get_bind()).has_table("global_indicator_kline"):
        return []
    clauses = [
        "symbol=:symbol",
        "open IS NOT NULL",
        "high IS NOT NULL",
        "low IS NOT NULL",
        "close IS NOT NULL",
        "volume IS NOT NULL",
        "open>0",
        "high>0",
        "low>0",
        "close>0",
        "volume>0",
    ]
    params: dict[str, Any] = {"symbol": str(stock_id or "").strip().lower(), "limit": max(1, min(limit, 5000))}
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
    return [
        {
            "date": str(row[0]),
            "open": row[1],
            "high": row[2],
            "low": row[3],
            "close": row[4],
            "volume": int(row[5] or 0),
            "kd_k": None,
            "kd_d": None,
            "boll_upper": None,
            "boll_mid": None,
            "boll_lower": None,
            "ma20": row[6],
            "ma20_slope_pct": None,
        }
        for row in rows
    ]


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
        d = datetime.strptime(b["date"], "%Y-%m-%d").date()
        k = _bucket_key(d, tf)
        if k not in buckets:
            buckets[k] = []
            order.append(k)
        buckets[k].append(b)
    out: list[dict[str, Any]] = []
    for k in order:
        grp = buckets[k]
        if not grp:
            continue
        first, last = grp[0], grp[-1]
        # 使用最後一個交易日作為此週/月的代表日期（符合圖表顯示習慣）
        last_d = datetime.strptime(last["date"], "%Y-%m-%d").date()
        out.append(
            {
                "date": str(last_d),
                "open": first["open"],
                "high": max(b["high"] for b in grp if b["high"] is not None),
                "low": min(b["low"] for b in grp if b["low"] is not None),
                "close": last["close"],
                "volume": sum(int(b.get("volume") or 0) for b in grp),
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
    return agg[-limit:]
