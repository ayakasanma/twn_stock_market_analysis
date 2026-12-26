from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Optional

import pandas as pd
from sqlalchemy import text
from sqlalchemy.orm import Session


SEVERITY_STRONG = "strong"
SEVERITY_MODERATE = "moderate"
SEVERITY_NORMAL = "normal"

ANOMALY_LOW_ACC = "low_accumulation"
ANOMALY_DEFENSE_BUY = "defense_buy"
ANOMALY_HIGH_DIST = "high_distribution"
ANOMALY_REBOUND_SELL = "rebound_sell"

TYPE_LABEL = {
    ANOMALY_LOW_ACC: "低檔囤貨",
    ANOMALY_DEFENSE_BUY: "破線防守大買",
    ANOMALY_HIGH_DIST: "高檔出貨",
    ANOMALY_REBOUND_SELL: "反彈倒貨",
}

TYPE_DIRECTION = {
    ANOMALY_LOW_ACC: "buy",
    ANOMALY_DEFENSE_BUY: "buy",
    ANOMALY_HIGH_DIST: "sell",
    ANOMALY_REBOUND_SELL: "sell",
}

SEVERITY_LABEL = {
    SEVERITY_STRONG: "強烈",
    SEVERITY_MODERATE: "中度",
    SEVERITY_NORMAL: "一般",
}


def _resolve_as_of(db: Session, stock_id: str, as_of: Optional[date]) -> date:
    if as_of:
        return as_of
    row = db.execute(
        text(
            """
            SELECT MAX(date) FROM kline_technical
            WHERE stock_id = :sid
              AND open IS NOT NULL AND high IS NOT NULL AND low IS NOT NULL AND close IS NOT NULL
              AND open > 0 AND high > 0 AND low > 0 AND close > 0
              AND volume IS NOT NULL AND volume > 0
            """
        ),
        {"sid": stock_id},
    ).fetchone()
    if row and row[0]:
        return pd.Timestamp(row[0]).date()
    return date.today()


def _severity(net_abs: float, vol: float) -> str:
    ratio = (net_abs / vol) if vol and vol > 0 else 0.0
    if net_abs >= 600 or (net_abs >= 300 and ratio >= 0.08):
        return SEVERITY_STRONG
    if net_abs >= 300 or ratio >= 0.05:
        return SEVERITY_MODERATE
    return SEVERITY_NORMAL


def _f(r, col):
    v = r[col]
    return float(v) if pd.notna(v) else None


def _safe_date_minus(d: date, days: int) -> date:
    try:
        return d - timedelta(days=days)
    except OverflowError:
        return date.min


def get_stock_branch_overlay(
    db: Session,
    stock_id: str,
    securities_trader_id: str,
    as_of: Optional[date] = None,
    lookback_days: int = 180,
) -> dict[str, Any]:
    """
    單一「股票 + 分點」疊圖資料 + 明顯異常偵測（含買方/賣方、嚴重度分級）。
    """
    as_of = _resolve_as_of(db, stock_id, as_of)
    start = _safe_date_minus(as_of, lookback_days * 2)

    krows = db.execute(
        text(
            """
            SELECT date, open, high, low, close, volume
            FROM kline_technical
            WHERE stock_id = :sid AND date >= :sd AND date <= :ed
              AND open IS NOT NULL AND high IS NOT NULL AND low IS NOT NULL AND close IS NOT NULL
              AND open > 0 AND high > 0 AND low > 0 AND close > 0
              AND volume IS NOT NULL AND volume > 0
            ORDER BY date
            """
        ),
        {"sid": stock_id, "sd": start.isoformat(), "ed": as_of.isoformat()},
    ).fetchall()

    empty_response = {
        "stock_id": stock_id,
        "securities_trader_id": securities_trader_id,
        "securities_trader": None,
        "as_of": str(as_of),
        "count": 0,
        "bars": [],
        "net_series": [],
        "branch_trades": [],
        "anomalies": [],
        "type_catalog": [
            {"type": t, "label": TYPE_LABEL[t], "direction": TYPE_DIRECTION[t]}
            for t in [ANOMALY_LOW_ACC, ANOMALY_DEFENSE_BUY, ANOMALY_HIGH_DIST, ANOMALY_REBOUND_SELL]
        ],
        "severity_catalog": [
            {"severity": s, "label": SEVERITY_LABEL[s]}
            for s in [SEVERITY_STRONG, SEVERITY_MODERATE, SEVERITY_NORMAL]
        ],
    }

    if not krows:
        return empty_response

    kdf = pd.DataFrame(krows, columns=["date", "open", "high", "low", "close", "volume"])
    kdf["date"] = pd.to_datetime(kdf["date"])
    for c in ["open", "high", "low", "close", "volume"]:
        kdf[c] = pd.to_numeric(kdf[c], errors="coerce")
    kdf = kdf.dropna(subset=["open", "high", "low", "close", "volume"])
    kdf = kdf[(kdf["close"] > 0) & (kdf["volume"] > 0)].sort_values("date").reset_index(drop=True)
    if kdf.empty:
        return empty_response

    brows = db.execute(
        text(
            """
            SELECT date, MAX(securities_trader) AS securities_trader,
                   SUM(buy) AS buy, SUM(sell) AS sell, AVG(price) AS avg_price
            FROM daily_chip
            WHERE stock_id = :sid
              AND securities_trader_id = :tid
              AND date >= :sd
              AND date <= :ed
            GROUP BY date
            ORDER BY date
            """
        ),
        {"sid": stock_id, "tid": securities_trader_id, "sd": start.isoformat(), "ed": as_of.isoformat()},
    ).fetchall()

    bdf = pd.DataFrame(brows, columns=["date", "securities_trader", "buy", "sell", "avg_price"])
    if not bdf.empty:
        bdf["date"] = pd.to_datetime(bdf["date"])
        bdf["buy"] = pd.to_numeric(bdf["buy"], errors="coerce").fillna(0.0)
        bdf["sell"] = pd.to_numeric(bdf["sell"], errors="coerce").fillna(0.0)
        bdf["net"] = bdf["buy"] - bdf["sell"]

    if "net" in bdf.columns and not bdf.empty:
        branch_slim = bdf[["date", "buy", "sell", "net"]]
    else:
        branch_slim = pd.DataFrame(
            {
                "date": pd.Series(dtype="datetime64[ns]"),
                "buy": pd.Series(dtype="float64"),
                "sell": pd.Series(dtype="float64"),
                "net": pd.Series(dtype="float64"),
            }
        )

    merged = kdf[["date", "close", "volume"]].merge(branch_slim, on="date", how="left")
    for col in ("buy", "sell", "net"):
        merged[col] = pd.to_numeric(merged[col], errors="coerce").fillna(0.0)
    merged["ma20"] = merged["close"].rolling(20, min_periods=10).mean()
    merged["low60"] = merged["close"].rolling(60, min_periods=20).min()
    merged["high60"] = merged["close"].rolling(60, min_periods=20).max()
    merged["prev20_low"] = merged["close"].shift(1).rolling(20, min_periods=10).min()
    merged["prev20_high"] = merged["close"].shift(1).rolling(20, min_periods=10).max()

    anomalies: list[dict[str, Any]] = []

    # 基本門檻：累積絕對值 >= 120 張 且 >= 當日量的 2.5%
    for _, r in merged.iterrows():
        d = pd.Timestamp(r["date"]).strftime("%Y-%m-%d")
        close = float(r["close"])
        net = float(r["net"])
        vol = float(r["volume"] or 0.0)
        net_abs = abs(net)
        if net_abs < 120 or vol <= 0:
            continue
        if net_abs / vol < 0.025:
            continue

        ma20 = _f(r, "ma20")
        low60 = _f(r, "low60")
        high60 = _f(r, "high60")
        prev20_low = _f(r, "prev20_low")
        prev20_high = _f(r, "prev20_high")

        a_type: Optional[str] = None

        if net > 0:
            # 買方異常：低檔囤貨 優先；其次破線防守大買
            if low60 is not None and close <= low60 * 1.08:
                a_type = ANOMALY_LOW_ACC
            elif (ma20 is not None and close < ma20 * 0.985) or (
                prev20_low is not None and close < prev20_low * 0.995
            ):
                a_type = ANOMALY_DEFENSE_BUY
        elif net < 0:
            # 賣方異常：高檔出貨 優先；其次反彈倒貨
            if high60 is not None and close >= high60 * 0.95:
                a_type = ANOMALY_HIGH_DIST
            elif (ma20 is not None and close > ma20 * 1.015) or (
                prev20_high is not None and close >= prev20_high * 0.995
            ):
                a_type = ANOMALY_REBOUND_SELL

        if not a_type:
            continue

        sev = _severity(net_abs, vol)
        direction = TYPE_DIRECTION[a_type]
        vol_pct = (net_abs / vol * 100.0) if vol > 0 else 0.0
        anomalies.append(
            {
                "date": d,
                "type": a_type,
                "label": TYPE_LABEL[a_type],
                "severity": sev,
                "severity_label": SEVERITY_LABEL[sev],
                "direction": direction,
                "net": round(net, 2),
                "close": round(close, 2),
                "volume": int(vol) if vol else 0,
                "volume_pct": round(vol_pct, 1),
                "detail": (
                    f"{TYPE_LABEL[a_type]}｜淨"
                    f"{'買' if direction == 'buy' else '賣'} {int(round(net_abs))} 張"
                    f"（佔當日量 {round(vol_pct, 1)}%）"
                ),
            }
        )

    branch_name = None
    if not bdf.empty and "securities_trader" in bdf.columns:
        name_series = bdf["securities_trader"].dropna()
        if len(name_series):
            branch_name = str(name_series.iloc[-1])

    bars = [
        {
            "date": pd.Timestamp(r["date"]).strftime("%Y-%m-%d"),
            "open": float(r["open"]),
            "high": float(r["high"]),
            "low": float(r["low"]),
            "close": float(r["close"]),
            "volume": float(r["volume"]) if pd.notna(r["volume"]) else None,
        }
        for _, r in kdf.iterrows()
    ]

    net_series = [
        {
            "date": pd.Timestamp(r["date"]).strftime("%Y-%m-%d"),
            "buy": float(r["buy"]),
            "sell": float(r["sell"]),
            "net": float(r["net"]),
        }
        for _, r in merged.iterrows()
    ]

    trades = []
    if not bdf.empty:
        for _, r in bdf.iterrows():
            trades.append(
                {
                    "date": pd.Timestamp(r["date"]).strftime("%Y-%m-%d"),
                    "buy": float(r["buy"]),
                    "sell": float(r["sell"]),
                    "net": float(r["net"]),
                    "avg_price": float(r["avg_price"]) if pd.notna(r["avg_price"]) else None,
                }
            )

    return {
        "stock_id": stock_id,
        "securities_trader_id": securities_trader_id,
        "securities_trader": branch_name,
        "as_of": str(as_of),
        "count": len(bars),
        "bars": bars,
        "net_series": net_series,
        "branch_trades": trades,
        "anomalies": anomalies,
        "type_catalog": empty_response["type_catalog"],
        "severity_catalog": empty_response["severity_catalog"],
    }
