# backend/services/screening_bulk.py - bulk data loaders for screening (avoid N+1)
from __future__ import annotations

from datetime import date, timedelta
from typing import Any

import pandas as pd
from sqlalchemy import text
from sqlalchemy.orm import Session

FOREIGN = "Foreign_Investor"
TRUST = "Investment_Trust"


def bulk_kline_on_date(db: Session, as_of: date) -> pd.DataFrame:
    rows = db.execute(
        text(
            """
            SELECT stock_id, volume, close, kd_k, kd_d
            FROM kline_technical WHERE date = :d
            """
        ),
        {"d": as_of},
    ).fetchall()
    if not rows:
        return pd.DataFrame(columns=["stock_id", "volume", "close", "kd_k", "kd_d"])
    df = pd.DataFrame(rows, columns=["stock_id", "volume", "close", "kd_k", "kd_d"])
    df["stock_id"] = df["stock_id"].astype(str)
    for c in ["volume", "close", "kd_k", "kd_d"]:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    return df


def bulk_institutional_nets(
    db: Session, as_of: date, lookbacks: tuple[int, ...] = (1, 5, 10)
) -> dict[str, dict[int, float | None]]:
    max_lb = max(lookbacks)
    start = as_of - timedelta(days=max_lb * 3)
    rows = db.execute(
        text(
            """
            SELECT stock_id, date, buy, sell
            FROM institutional_daily
            WHERE name IN (:f, :t) AND date <= :ed AND date > :sd
            ORDER BY stock_id, date
            """
        ),
        {"f": FOREIGN, "t": TRUST, "ed": as_of, "sd": start},
    ).fetchall()
    out: dict[str, dict[int, float | None]] = {}
    if not rows:
        return out
    df = pd.DataFrame(rows, columns=["stock_id", "date", "buy", "sell"])
    df["stock_id"] = df["stock_id"].astype(str)
    df["date"] = pd.to_datetime(df["date"])
    # institutional_daily stores shares; every screening API exposes board lots.
    df["net"] = (
        pd.to_numeric(df["buy"], errors="coerce").fillna(0)
        - pd.to_numeric(df["sell"], errors="coerce").fillna(0)
    ) / 1000.0
    daily = df.groupby(["stock_id", "date"], as_index=False)["net"].sum()
    for sid, g in daily.groupby("stock_id"):
        g = g.sort_values("date")
        nets: dict[int, float | None] = {}
        for lb in lookbacks:
            tail = g.tail(lb)
            nets[lb] = float(tail["net"].sum()) if len(tail) >= lb else None
        out[str(sid)] = nets
    return out


def bulk_branch_nets(
    db: Session, as_of: date, lookbacks: tuple[int, ...] = (1, 5, 10)
) -> dict[str, dict[int, float | None]]:
    """Return broker-branch net buying in lots for the last N covered sessions.

    Missing sessions remain unavailable; they are never converted to zero.
    """
    max_lb = max(lookbacks)
    rows = db.execute(
        text(
            """
            SELECT stock_id, date, SUM(buy) - SUM(sell) AS net
            FROM daily_chip
            WHERE date <= :ed AND date > :sd
            GROUP BY stock_id, date
            ORDER BY stock_id, date
            """
        ),
        {"ed": as_of, "sd": as_of - timedelta(days=max_lb * 3)},
    ).fetchall()
    if not rows:
        return {}
    df = pd.DataFrame(rows, columns=["stock_id", "date", "net"])
    df["stock_id"] = df["stock_id"].astype(str)
    df["date"] = pd.to_datetime(df["date"])
    df["net"] = pd.to_numeric(df["net"], errors="coerce")
    out: dict[str, dict[int, float | None]] = {}
    for sid, group in df.groupby("stock_id"):
        group = group.dropna(subset=["net"]).sort_values("date")
        out[str(sid)] = {
            lb: (float(group.tail(lb)["net"].sum()) if len(group) >= lb else None)
            for lb in lookbacks
        }
    return out


def bulk_branch_factors(db: Session, as_of: date) -> dict[str, dict[str, Any]]:
    """Compute point-in-time top-branch concentration and top-10 balance."""
    rows = db.execute(
        text(
            """
            SELECT stock_id, securities_trader_id, SUM(buy) AS buy, SUM(sell) AS sell
            FROM daily_chip
            WHERE date = :d
            GROUP BY stock_id, securities_trader_id
            """
        ),
        {"d": as_of},
    ).fetchall()
    if not rows:
        return {}
    volumes = {
        str(row[0]): float(row[1] or 0)
        for row in db.execute(
            text("SELECT stock_id, volume FROM kline_technical WHERE date=:d"),
            {"d": as_of},
        ).fetchall()
    }
    df = pd.DataFrame(rows, columns=["stock_id", "trader_id", "buy", "sell"])
    df["stock_id"] = df["stock_id"].astype(str)
    df["buy"] = pd.to_numeric(df["buy"], errors="coerce").fillna(0.0)
    df["sell"] = pd.to_numeric(df["sell"], errors="coerce").fillna(0.0)
    df["net"] = df["buy"] - df["sell"]
    out: dict[str, dict[str, Any]] = {}
    for sid, group in df.groupby("stock_id"):
        ordered = group.sort_values("net", ascending=False)
        positive = ordered[ordered["net"] > 0]["net"]
        negative = ordered[ordered["net"] < 0]["net"]
        top10_buy = float(positive.head(10).sum()) if len(positive) else 0.0
        top10_sell = float(negative.tail(10).sum()) if len(negative) else 0.0
        max_buy = float(positive.max()) if len(positive) else 0.0
        max_sell = abs(float(negative.min())) if len(negative) else 0.0
        market_volume = float(volumes.get(str(sid), 0.0))
        buy_ratio = max_buy / market_volume if market_volume > 0 else None
        sell_ratio = max_sell / market_volume if market_volume > 0 else None
        if buy_ratio is not None and (sell_ratio is None or buy_ratio >= sell_ratio):
            max_side = "buy"
            max_ratio = buy_ratio
        else:
            max_side = "sell"
            max_ratio = sell_ratio
        out[str(sid)] = {
            "available": True,
            "market_volume": int(market_volume),
            "max_side": max_side,
            "max_ratio": float(max_ratio) if max_ratio is not None else None,
            "max_buy_net": max_buy,
            "max_sell_net": max_sell,
            "top10_buy_net": top10_buy,
            "top10_sell_net": top10_sell,
            "top10_balance_ratio": (
                top10_buy / abs(top10_sell) if top10_sell < 0 else None
            ),
        }
    return out


def bulk_trust_metrics(db: Session, as_of: date, sessions: int = 10) -> dict[str, dict[str, Any]]:
    """Return investment-trust net lots, continuity and net/volume ratios."""
    rows = db.execute(
        text(
            """
            SELECT i.stock_id, i.date, SUM(i.buy) AS buy, SUM(i.sell) AS sell,
                   MAX(k.volume) AS volume
            FROM institutional_daily i
            LEFT JOIN kline_technical k
              ON k.stock_id=i.stock_id AND k.date=i.date
            WHERE i.name=:name AND i.date<=:ed AND i.date>:sd
            GROUP BY i.stock_id, i.date
            ORDER BY i.stock_id, i.date
            """
        ),
        {
            "name": "Investment_Trust",
            "ed": as_of,
            "sd": as_of - timedelta(days=max(10, sessions) * 3),
        },
    ).fetchall()
    if not rows:
        return {}
    df = pd.DataFrame(rows, columns=["stock_id", "date", "buy", "sell", "volume"])
    df["stock_id"] = df["stock_id"].astype(str)
    df["date"] = pd.to_datetime(df["date"])
    df["net_lots"] = (
        pd.to_numeric(df["buy"], errors="coerce").fillna(0.0)
        - pd.to_numeric(df["sell"], errors="coerce").fillna(0.0)
    ) / 1000.0
    df["volume"] = pd.to_numeric(df["volume"], errors="coerce")
    out: dict[str, dict[str, Any]] = {}
    for sid, group in df.groupby("stock_id"):
        group = group.sort_values("date").tail(max(2, sessions))
        if group.empty:
            continue
        last = group.iloc[-1]
        consecutive = 0
        for value in reversed(group["net_lots"].tolist()):
            if float(value) > 0:
                consecutive += 1
            else:
                break
        last_two = group.tail(2)
        last_two_volume = float(last_two["volume"].fillna(0.0).sum())
        latest_volume = float(last["volume"] or 0.0) if pd.notna(last["volume"]) else 0.0
        out[str(sid)] = {
            "available": True,
            "as_of": str(last["date"].date()),
            "net_1d_lots": float(last["net_lots"]),
            "net_2d_lots": float(last_two["net_lots"].sum()),
            "consecutive_buy_days": consecutive,
            "two_day_buy": bool(len(last_two) >= 2 and (last_two["net_lots"] > 0).all()),
            "ratio_1d_pct": (float(last["net_lots"]) / latest_volume * 100.0 if latest_volume > 0 else None),
            "ratio_2d_pct": (
                float(last_two["net_lots"].sum()) / last_two_volume * 100.0
                if len(last_two) >= 2 and last_two_volume > 0
                else None
            ),
        }
    return out


def bulk_custodian_structure(db: Session, as_of: date) -> dict[str, dict[str, Any]]:
    """Compare the latest two TDCC snapshots without using future publications.

    Levels 1-5 are treated as small-holder accounts and levels 15-16 as large
    holdings. The exact buckets and snapshot dates are returned for disclosure.
    """
    rows = db.execute(
        text(
            """
            SELECT stock_id, date, holding_shares_level, people, percent
            FROM custodian_shareholders
            WHERE date<=:ed AND holding_shares_level!='17'
            ORDER BY stock_id, date
            """
        ),
        {"ed": as_of},
    ).fetchall()
    if not rows:
        return {}
    df = pd.DataFrame(rows, columns=["stock_id", "date", "level", "people", "percent"])
    df["stock_id"] = df["stock_id"].astype(str)
    df["date"] = pd.to_datetime(df["date"])
    df["level"] = df["level"].astype(str)
    df["people"] = pd.to_numeric(df["people"], errors="coerce").fillna(0.0)
    df["percent"] = pd.to_numeric(df["percent"], errors="coerce").fillna(0.0)
    out: dict[str, dict[str, Any]] = {}
    for sid, group in df.groupby("stock_id"):
        dates = sorted(group["date"].dropna().unique())[-2:]
        if not dates:
            continue
        snapshots: list[dict[str, Any]] = []
        for snap_date in dates:
            snap = group[group["date"] == snap_date]
            snapshots.append(
                {
                    "date": str(pd.Timestamp(snap_date).date()),
                    "small_people": float(snap[snap["level"].isin({"1", "2", "3", "4", "5"})]["people"].sum()),
                    "small_percent": float(snap[snap["level"].isin({"1", "2", "3", "4", "5"})]["percent"].sum()),
                    "large_percent": float(snap[snap["level"].isin({"15", "16"})]["percent"].sum()),
                }
            )
        current = snapshots[-1]
        previous = snapshots[-2] if len(snapshots) >= 2 else None
        out[str(sid)] = {
            "available": previous is not None,
            "as_of": current["date"],
            "previous_date": previous["date"] if previous else None,
            "small_people": int(current["small_people"]),
            "small_people_change": (
                int(current["small_people"] - previous["small_people"]) if previous else None
            ),
            "small_percent": current["small_percent"],
            "small_percent_change": (
                current["small_percent"] - previous["small_percent"] if previous else None
            ),
            "large_percent": current["large_percent"],
            "large_percent_change": (
                current["large_percent"] - previous["large_percent"] if previous else None
            ),
        }
    return out


def bulk_custodian_change(db: Session, as_of: date) -> dict[str, dict[str, Any]]:
    rows = db.execute(
        text(
            """
            SELECT stock_id, date, people
            FROM custodian_shareholders
            WHERE holding_shares_level = '17' AND date <= :ed
            ORDER BY stock_id, date DESC
            """
        ),
        {"ed": as_of},
    ).fetchall()
    out: dict[str, dict[str, Any]] = {}
    if not rows:
        return out
    df = pd.DataFrame(rows, columns=["stock_id", "date", "people"])
    df["stock_id"] = df["stock_id"].astype(str)
    for sid, g in df.groupby("stock_id"):
        g = g.head(3)
        if len(g) < 1:
            continue
        people = int(g.iloc[0]["people"]) if g.iloc[0]["people"] is not None else None
        delta = None
        if len(g) >= 2:
            delta = float(g.iloc[0]["people"] - g.iloc[-1]["people"])
        out[str(sid)] = {"people": people, "delta": delta}
    return out


def bulk_price_change_pct(
    db: Session, as_of: date, lookback: int
) -> dict[str, float | None]:
    start = as_of - timedelta(days=lookback * 3)
    rows = db.execute(
        text(
            """
            SELECT stock_id, date, close
            FROM kline_technical
            WHERE date <= :ed AND date > :sd
            ORDER BY stock_id, date
            """
        ),
        {"ed": as_of, "sd": start},
    ).fetchall()
    out: dict[str, float | None] = {}
    if not rows:
        return out
    df = pd.DataFrame(rows, columns=["stock_id", "date", "close"])
    df["stock_id"] = df["stock_id"].astype(str)
    df["close"] = pd.to_numeric(df["close"], errors="coerce")
    for sid, g in df.groupby("stock_id"):
        g = g.sort_values("date").tail(lookback + 1)
        if len(g) < 2:
            out[str(sid)] = None
            continue
        old_c, new_c = g["close"].iloc[0], g["close"].iloc[-1]
        if old_c and old_c > 0:
            out[str(sid)] = float((new_c - old_c) / old_c * 100)
        else:
            out[str(sid)] = None
    return out


def bulk_foreign_trust_series(
    db: Session, as_of: date, n_days: int = 15
) -> tuple[pd.DataFrame, pd.DataFrame]:
    start = as_of - timedelta(days=n_days * 3)
    rows = db.execute(
        text(
            """
            SELECT stock_id, date, name, buy, sell
            FROM institutional_daily
            WHERE date <= :ed AND date > :sd
            ORDER BY stock_id, date
            """
        ),
        {"ed": as_of, "sd": start},
    ).fetchall()
    empty = pd.DataFrame(columns=["stock_id", "date", "net"])
    if not rows:
        return empty, empty
    df = pd.DataFrame(rows, columns=["stock_id", "date", "name", "buy", "sell"])
    df["stock_id"] = df["stock_id"].astype(str)
    df["date"] = pd.to_datetime(df["date"])
    df["net"] = (
        pd.to_numeric(df["buy"], errors="coerce").fillna(0)
        - pd.to_numeric(df["sell"], errors="coerce").fillna(0)
    ) / 1000.0
    fdf = df[df["name"] == FOREIGN].groupby(["stock_id", "date"], as_index=False)["net"].sum()
    tdf = df[df["name"] == TRUST].groupby(["stock_id", "date"], as_index=False)["net"].sum()
    return fdf, tdf


def bulk_kd_cross(db: Session, as_of: date) -> dict[str, str | None]:
    start = as_of - timedelta(days=30)
    rows = db.execute(
        text(
            """
            SELECT stock_id, date, kd_k, kd_d
            FROM kline_technical
            WHERE date <= :ed AND date > :sd
            ORDER BY stock_id, date
            """
        ),
        {"ed": as_of, "sd": start},
    ).fetchall()
    out: dict[str, str | None] = {}
    if not rows:
        return out
    df = pd.DataFrame(rows, columns=["stock_id", "date", "k", "d"])
    df["stock_id"] = df["stock_id"].astype(str)
    for sid, g in df.groupby("stock_id"):
        g = g.dropna(subset=["k", "d"]).sort_values("date")
        if len(g) < 2:
            out[str(sid)] = None
            continue
        prev, cur = g.iloc[-2], g.iloc[-1]
        if prev["k"] <= prev["d"] and cur["k"] > cur["d"]:
            out[str(sid)] = "golden"
        elif prev["k"] >= prev["d"] and cur["k"] < cur["d"]:
            out[str(sid)] = "death"
        else:
            out[str(sid)] = "neutral"
    return out
