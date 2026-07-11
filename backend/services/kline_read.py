"""從 DB 讀取 K 線序列（供圖表與 AI），支援 D/W/M 時間框架聚合。"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Literal, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.models import KLineTechnical, StockBasic

Timeframe = Literal["D", "W", "M"]


def get_stock_name(db: Session, stock_id: str) -> Optional[str]:
    row = db.execute(
        select(StockBasic.name).where(StockBasic.stock_id == stock_id)
    ).scalar_one_or_none()
    return str(row) if row else None


def _to_daily_bars(
    db: Session,
    stock_id: str,
    start: Optional[date],
    end: Optional[date],
    limit: int,
) -> list[dict[str, Any]]:
    stmt = select(KLineTechnical).where(KLineTechnical.stock_id == stock_id)
    if start is not None:
        stmt = stmt.where(KLineTechnical.date >= start)
    if end is not None:
        stmt = stmt.where(KLineTechnical.date <= end)
    stmt = stmt.order_by(KLineTechnical.date.desc()).limit(max(1, min(limit, 5000)))
    rows = list(db.execute(stmt).scalars().all())
    rows.reverse()
    return [
        {
            "date": str(r.date),
            "open": r.open,
            "high": r.high,
            "low": r.low,
            "close": r.close,
            "volume": int(r.volume or 0),
            "kd_k": r.kd_k,
            "kd_d": r.kd_d,
            "boll_upper": r.boll_upper,
            "boll_mid": r.boll_mid,
            "boll_lower": r.boll_lower,
            "ma20": r.ma20,
            "ma20_slope_pct": r.ma20_slope_pct,
        }
        for r in rows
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


def get_kline_series(
    db: Session,
    stock_id: str,
    start: Optional[date] = None,
    end: Optional[date] = None,
    limit: int = 240,
    tf: Timeframe = "D",
) -> list[dict[str, Any]]:
    """讀取 K 線序列；tf=D/W/M 會聚合。
    當 tf 非 D 時，limit 代表「聚合後」的 bar 數，會自動拉更多日線來聚合。
    """
    tf = tf.upper()  # type: ignore[assignment]
    if tf not in ("D", "W", "M"):
        tf = "D"
    if tf == "D":
        return _to_daily_bars(db, stock_id, start, end, limit)
    # 週/月：拉足夠的日線資料 (weekly: 5x; monthly: 22x)
    multiplier = 6 if tf == "W" else 24
    raw_limit = min(5000, max(limit * multiplier, 100))
    bars = _to_daily_bars(db, stock_id, start, end, raw_limit)
    agg = _aggregate(bars, tf)
    # 取最後 limit 根
    return agg[-limit:]
