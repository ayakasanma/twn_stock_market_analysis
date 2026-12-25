# backend/services/backtest.py - 簡易回測：強勢買進訊號持有 N 日報酬
from __future__ import annotations

from datetime import date, datetime
from typing import List
from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.services.screening_engine import (
    screening_seven_factors,
    screening_high_risk,
    generate_signal,
)


def _to_date(value: date | datetime | str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def backtest_strong_buy(
    db: Session,
    start_date: date,
    end_date: date,
    hold_days: int = 5,
    min_volume: int = 1000,
) -> List[dict]:
    """
    回測：每個交易日若出現強勢買進（七因子>=5 且非高危險），則以收盤價買進，hold_days 日後收盤賣出，計算報酬率。
    """
    rows = db.execute(
        text("""
            SELECT DISTINCT date FROM kline_technical
            WHERE date >= :sd AND date <= :ed
              AND close IS NOT NULL AND close > 0
              AND volume IS NOT NULL AND volume > 0
            ORDER BY date
        """),
        {"sd": _to_date(start_date).isoformat(), "ed": _to_date(end_date).isoformat()},
    ).fetchall()
    if not rows:
        return []
    trading_dates = [_to_date(r[0]) for r in rows if r and r[0] is not None]
    results = []
    for i, d in enumerate(trading_dates):
        if i + hold_days >= len(trading_dates):
            break
        seven = screening_seven_factors(db, d, min_volume=min_volume)
        high_risk_ids = {x["stock_id"] for x in screening_high_risk(db, d, min_volume=min_volume)}
        sell_date = trading_dates[i + hold_days]
        sell_date_iso = sell_date.isoformat()
        for item in seven:
            if item.get("count_bull", 0) < 5 or item["stock_id"] in high_risk_ids:
                continue
            sig = generate_signal(db, item["stock_id"], d, seven_result=item, high_risk_result=None)
            if sig.get("signal_type") != "strong_buy":
                continue
            buy_price = sig.get("close")
            if not buy_price or buy_price <= 0:
                continue
            sell_row = db.execute(
                text("""
                    SELECT close FROM kline_technical
                    WHERE stock_id = :sid AND date = :d
                      AND close IS NOT NULL AND close > 0
                      AND volume IS NOT NULL AND volume > 0
                """),
                {"sid": item["stock_id"], "d": sell_date_iso},
            ).fetchone()
            if not sell_row or not sell_row[0] or float(sell_row[0]) <= 0:
                continue
            sell_price = float(sell_row[0])
            ret_pct = (sell_price - float(buy_price)) / float(buy_price) * 100.0
            results.append({
                "stock_id": item["stock_id"],
                "name": item.get("name", ""),
                "buy_date": d.isoformat(),
                "sell_date": sell_date_iso,
                "buy_price": round(float(buy_price), 2),
                "sell_price": round(sell_price, 2),
                "return_pct": round(ret_pct, 2),
            })
    return results
