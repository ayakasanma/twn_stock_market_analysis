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
    df["net"] = pd.to_numeric(df["buy"], errors="coerce").fillna(0) - pd.to_numeric(
        df["sell"], errors="coerce"
    ).fillna(0)
    daily = df.groupby(["stock_id", "date"], as_index=False)["net"].sum()
    for sid, g in daily.groupby("stock_id"):
        g = g.sort_values("date")
        nets: dict[int, float | None] = {}
        for lb in lookbacks:
            tail = g.tail(lb)
            nets[lb] = float(tail["net"].sum()) if len(tail) >= lb else None
        out[str(sid)] = nets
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
    df["net"] = pd.to_numeric(df["buy"], errors="coerce").fillna(0) - pd.to_numeric(
        df["sell"], errors="coerce"
    ).fillna(0)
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
