# backend/services/screening_bulk.py - bulk data loaders for screening (avoid N+1)
from __future__ import annotations

import math
from datetime import date, datetime, timedelta
from typing import Any

import numpy as np
import pandas as pd
from sqlalchemy import text
from sqlalchemy.orm import Session

FOREIGN = "Foreign_Investor"
TRUST = "Investment_Trust"
MAX_TDCC_STALE_DAYS = 21


def _to_date(value: date | datetime | str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _calendar_window(trading_sessions: int) -> int:
    # Account for weekends plus Taiwan's 9-12 calendar-day Lunar New Year closure.
    return max(25, int(trading_sessions) * 3 + 12)


def _safe_date_minus(d: date, days: int) -> date:
    try:
        return d - timedelta(days=days)
    except OverflowError:
        return date.min


def _recent_market_trading_dates(db: Session, as_of_d: date, limit: int = 30) -> list[date]:
    """Return ascending distinct positive-volume market trading dates <= as_of_d."""
    try:
        rows = db.execute(
            text(
                """
                SELECT DISTINCT date
                FROM kline_technical
                WHERE date IS NOT NULL
                  AND date <= :ed
                  AND close IS NOT NULL AND close > 0
                  AND volume IS NOT NULL AND volume > 0
                ORDER BY date DESC
                LIMIT :lim
                """
            ),
            {"ed": as_of_d.isoformat(), "lim": max(5, int(limit))},
        ).fetchall()
    except Exception:
        return []
    out: list[date] = []
    for r in rows:
        if not r or r[0] is None:
            continue
        try:
            out.append(_to_date(r[0]))
        except Exception:
            continue
    out.sort()
    return out


def _trading_sessions_behind(last_d: date, as_of_d: date, market_dates: list[date]) -> int:
    """Count how many market trading sessions strictly after last_d up to as_of_d."""
    if last_d >= as_of_d:
        return 0
    if market_dates:
        # Count observed market sessions strictly after last_d and <= as_of_d.
        after = sum(1 for d in market_dates if last_d < d <= as_of_d)
        if last_d >= market_dates[0]:
            return after
        # last_d predates our lookback slice; lower-bound by slice length + weekday estimate.
        return max(after, len(market_dates))
    # Fallback when kline_technical is unavailable (e.g. minimal unit-test schema): count weekdays.
    cur = last_d + timedelta(days=1)
    weekdays = 0
    while cur <= as_of_d:
        if cur.weekday() < 5:
            weekdays += 1
        cur += timedelta(days=1)
    return weekdays


def _kline_ohlc_cols(db: Session) -> tuple[str, ...]:
    """Return which of (open, high, low) exist on kline_technical for minimal-schema compatibility."""
    try:
        cols = {
            str(row[1]).lower()
            for row in db.execute(text("PRAGMA table_info(kline_technical)")).fetchall()
            if row and len(row) > 1 and row[1]
        }
    except Exception:
        return ()
    return tuple(c for c in ("open", "high", "low") if c in cols)


def _kline_ohlc_positive_clause(ohlc_cols: tuple[str, ...]) -> str:
    if not ohlc_cols:
        return ""
    return " " + " ".join(
        f"AND {col} IS NOT NULL AND typeof({col}) IN ('integer', 'real') AND {col} > 0 AND {col} < 9e999"
        for col in ohlc_cols
    )


def bulk_kline_on_date(db: Session, as_of: date) -> pd.DataFrame:
    as_of_iso = _to_date(as_of).isoformat()
    ohlc_cols = _kline_ohlc_cols(db)
    ohlc_select = (", " + ", ".join(ohlc_cols)) if ohlc_cols else ""
    ohlc_clause = _kline_ohlc_positive_clause(ohlc_cols)
    rows = db.execute(
        text(
            f"""
            SELECT stock_id, volume, close, kd_k, kd_d{ohlc_select}
            FROM kline_technical
            WHERE date = :d
              AND close IS NOT NULL AND close > 0
              AND volume IS NOT NULL AND volume > 0{ohlc_clause}
            """
        ),
        {"d": as_of_iso},
    ).fetchall()
    if not rows:
        return pd.DataFrame(columns=["stock_id", "volume", "close", "kd_k", "kd_d"])
    cols = ["stock_id", "volume", "close", "kd_k", "kd_d", *ohlc_cols]
    df = pd.DataFrame(rows, columns=cols)
    df["stock_id"] = df["stock_id"].astype(str)
    for c in ["volume", "close", "kd_k", "kd_d", *ohlc_cols]:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    valid = (
        np.isfinite(df["volume"].to_numpy(dtype=np.float64, na_value=np.nan))
        & (df["volume"] > 0)
        & np.isfinite(df["close"].to_numpy(dtype=np.float64, na_value=np.nan))
        & (df["close"] > 0)
    )
    for c in ohlc_cols:
        arr = df[c].to_numpy(dtype=np.float64, na_value=np.nan)
        valid = valid & np.isfinite(arr) & (arr > 0)
    df = df.loc[valid, ["stock_id", "volume", "close", "kd_k", "kd_d"]].copy()
    for c in ("kd_k", "kd_d"):
        arr = df[c].to_numpy(dtype=np.float64, na_value=np.nan)
        df[c] = np.where(np.isfinite(arr), arr, np.nan)
    return df.reset_index(drop=True)


def bulk_institutional_nets(
    db: Session,
    as_of: date,
    lookbacks: tuple[int, ...] = (1, 5, 10),
    strict_recency: bool = False,
) -> dict[str, dict[int, float | None]]:
    if not lookbacks:
        return {}
    as_of_d = _to_date(as_of)
    max_lb = max(lookbacks)
    start = _safe_date_minus(as_of_d, _calendar_window(max_lb))
    rows = db.execute(
        text(
            """
            SELECT stock_id, date, buy, sell
            FROM institutional_daily
            WHERE name IN (:f, :t) AND date <= :ed AND date > :sd
            ORDER BY stock_id, date
            """
        ),
        {"f": FOREIGN, "t": TRUST, "ed": as_of_d.isoformat(), "sd": start.isoformat()},
    ).fetchall()
    out: dict[str, dict[int, float | None]] = {}
    if not rows:
        return out
    df = pd.DataFrame(rows, columns=["stock_id", "date", "buy", "sell"])
    df["stock_id"] = df["stock_id"].astype(str)
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    df = df.dropna(subset=["date"])
    # institutional_daily stores shares; every screening API exposes board lots.
    buy_s = pd.to_numeric(df["buy"], errors="coerce")
    sell_s = pd.to_numeric(df["sell"], errors="coerce")
    df["buy"] = buy_s.where(np.isfinite(buy_s), 0.0)
    df["sell"] = sell_s.where(np.isfinite(sell_s), 0.0)
    with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
        net_s = (df["buy"] - df["sell"]) / 1000.0
        df["net"] = net_s.where(np.isfinite(net_s), 0.0)
        daily = df.groupby(["stock_id", "date"], as_index=False)["net"].sum()
        for sid, g in daily.groupby("stock_id", sort=False):
            g = g.sort_values("date")
            if strict_recency and (g.empty or pd.Timestamp(g["date"].iloc[-1]).date() != as_of_d):
                continue
            nets: dict[int, float | None] = {}
            for lb in lookbacks:
                tail = g.tail(lb)
                if len(tail) >= lb:
                    s_val = float(tail["net"].sum())
                    nets[lb] = s_val if math.isfinite(s_val) else None
                else:
                    nets[lb] = None
            out[str(sid)] = nets
    return out


def bulk_branch_nets(
    db: Session,
    as_of: date,
    lookbacks: tuple[int, ...] = (1, 5, 10),
    strict_recency: bool = False,
) -> dict[str, dict[Any, Any]]:
    """Return broker-branch net buying in lots for the last N covered sessions.

    Missing sessions remain unavailable; they are never converted to zero.
    Also attaches ``main_5d_vol_pct`` (5d branch net lots / 5d K-line volume lots * 100)
    and ``branch_as_of`` (latest covered branch session date <= as_of).
    """
    if not lookbacks:
        return {}
    as_of_d = _to_date(as_of)
    max_lb = max(max(lookbacks), 5)
    start = _safe_date_minus(as_of_d, _calendar_window(max_lb))
    rows = db.execute(
        text(
            """
            SELECT stock_id, date,
                   SUM(CASE WHEN typeof(buy) IN ('integer', 'real') AND ABS(buy) < 9e999 THEN buy ELSE 0 END)
                   - SUM(CASE WHEN typeof(sell) IN ('integer', 'real') AND ABS(sell) < 9e999 THEN sell ELSE 0 END) AS net
            FROM daily_chip
            WHERE date <= :ed AND date > :sd
            GROUP BY stock_id, date
            ORDER BY stock_id, date
            """
        ),
        {"ed": as_of_d.isoformat(), "sd": start.isoformat()},
    ).fetchall()
    if not rows:
        return {}
    vol_map: dict[tuple[str, str], float] = {}
    try:
        vrows = db.execute(
            text(
                """
                SELECT stock_id, date, volume
                FROM kline_technical
                WHERE date <= :ed AND date > :sd
                  AND volume IS NOT NULL AND typeof(volume) IN ('integer', 'real')
                  AND volume > 0 AND volume < 9e999
                """
            ),
            {"ed": as_of_d.isoformat(), "sd": start.isoformat()},
        ).fetchall()
        for r in vrows:
            if not r or r[0] is None or r[1] is None or r[2] is None:
                continue
            try:
                vf = float(r[2])
            except (TypeError, ValueError):
                continue
            if math.isfinite(vf) and vf > 0.0:
                vol_map[(str(r[0]), str(r[1])[:10])] = vf
    except Exception:
        vol_map = {}

    df = pd.DataFrame(rows, columns=["stock_id", "date", "net"])
    df["stock_id"] = df["stock_id"].astype(str)
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    df = df.dropna(subset=["date"])
    net_s = pd.to_numeric(df["net"], errors="coerce")
    df["net"] = net_s.where(np.isfinite(net_s), np.nan)
    out: dict[str, dict[Any, Any]] = {}
    for sid, group in df.groupby("stock_id", sort=False):
        group = group.dropna(subset=["net"]).sort_values("date")
        if group.empty:
            continue
        last_d = pd.Timestamp(group["date"].iloc[-1]).date()
        if strict_recency and last_d != as_of_d:
            continue
        nets_b: dict[Any, Any] = {}
        for lb in lookbacks:
            if len(group) >= lb:
                with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
                    s_val = float(group.tail(lb)["net"].sum())
                nets_b[lb] = s_val if math.isfinite(s_val) else None
            else:
                nets_b[lb] = None
        main_5d_vol_pct: float | None = None
        if len(group) >= 5:
            tail5 = group.tail(5)
            with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
                net5 = float(tail5["net"].sum())
                vol5 = sum(
                    vol_map.get((str(sid), str(pd.Timestamp(dt).date())), 0.0)
                    for dt in tail5["date"].tolist()
                )
            if math.isfinite(net5) and math.isfinite(vol5) and vol5 > 0.0:
                pct5 = net5 / vol5 * 100.0
                if math.isfinite(pct5):
                    main_5d_vol_pct = float(pct5)
        nets_b["main_5d_vol_pct"] = main_5d_vol_pct
        nets_b["branch_as_of"] = last_d.isoformat()
        out[str(sid)] = nets_b
    return out


def bulk_branch_factors(db: Session, as_of: date) -> dict[str, dict[str, Any]]:
    """Compute point-in-time top-branch concentration and top-10 balance."""
    as_of_iso = _to_date(as_of).isoformat()
    rows = db.execute(
        text(
            """
            SELECT stock_id, securities_trader_id,
                   SUM(CASE WHEN typeof(buy) IN ('integer', 'real') AND ABS(buy) < 9e999 THEN buy ELSE 0 END) AS buy,
                   SUM(CASE WHEN typeof(sell) IN ('integer', 'real') AND ABS(sell) < 9e999 THEN sell ELSE 0 END) AS sell
            FROM daily_chip
            WHERE date = :d
            GROUP BY stock_id, securities_trader_id
            """
        ),
        {"d": as_of_iso},
    ).fetchall()
    if not rows:
        return {}
    volumes: dict[str, float] = {}
    for row in db.execute(
        text(
            """
            SELECT stock_id, volume FROM kline_technical
            WHERE date = :d AND volume IS NOT NULL AND volume > 0
            """
        ),
        {"d": as_of_iso},
    ).fetchall():
        if not row or not row[0] or row[1] is None:
            continue
        try:
            vol_f = float(row[1])
        except (TypeError, ValueError):
            continue
        if math.isfinite(vol_f) and vol_f > 0.0:
            volumes[str(row[0])] = vol_f
    df = pd.DataFrame(rows, columns=["stock_id", "trader_id", "buy", "sell"])
    df["stock_id"] = df["stock_id"].astype(str)
    buy_s = pd.to_numeric(df["buy"], errors="coerce")
    sell_s = pd.to_numeric(df["sell"], errors="coerce")
    df["buy"] = buy_s.where(np.isfinite(buy_s), 0.0)
    df["sell"] = sell_s.where(np.isfinite(sell_s), 0.0)
    with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
        net_s = df["buy"] - df["sell"]
    df["net"] = net_s.where(np.isfinite(net_s), 0.0)
    out: dict[str, dict[str, Any]] = {}
    for sid, group in df.groupby("stock_id", sort=False):
        ordered = group.sort_values("net", ascending=False)
        positive = ordered[ordered["net"] > 0]["net"]
        negative = ordered[ordered["net"] < 0]["net"]
        with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
            top10_buy = float(positive.head(10).sum()) if len(positive) else 0.0
            top10_sell = float(negative.tail(10).sum()) if len(negative) else 0.0
        max_buy = float(positive.max()) if len(positive) else 0.0
        max_sell = abs(float(negative.min())) if len(negative) else 0.0
        if not math.isfinite(top10_buy):
            top10_buy = 0.0
        if not math.isfinite(top10_sell):
            top10_sell = 0.0
        if not math.isfinite(max_buy):
            max_buy = 0.0
        if not math.isfinite(max_sell):
            max_sell = 0.0
        market_volume = float(volumes.get(str(sid), 0.0))
        if not math.isfinite(market_volume) or market_volume < 0.0:
            market_volume = 0.0
        with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
            buy_ratio = (max_buy / market_volume) if market_volume > 0 else None
            sell_ratio = (max_sell / market_volume) if market_volume > 0 else None
            if buy_ratio is not None and not math.isfinite(buy_ratio):
                buy_ratio = None
            if sell_ratio is not None and not math.isfinite(sell_ratio):
                sell_ratio = None
            if buy_ratio is not None and (sell_ratio is None or buy_ratio >= sell_ratio):
                max_side = "buy"
                max_ratio = buy_ratio
            else:
                max_side = "sell"
                max_ratio = sell_ratio
            # Unanimous buyers (top10_buy > 0 and zero selling branches) previously collapsed
            # to None and falsely failed top10_ok / f2_bull; cap cleanly at finite 99.0.
            if top10_sell < 0:
                raw_t10_ratio: float | None = top10_buy / abs(top10_sell)
            elif top10_buy > 0:
                raw_t10_ratio = 99.0
            else:
                raw_t10_ratio = None
        t10_ratio = float(raw_t10_ratio) if raw_t10_ratio is not None and math.isfinite(raw_t10_ratio) else None
        out[str(sid)] = {
            "available": True,
            "market_volume": int(market_volume),
            "max_side": max_side,
            "max_ratio": float(max_ratio) if max_ratio is not None and math.isfinite(max_ratio) else None,
            "max_buy_net": max_buy,
            "max_sell_net": max_sell,
            "top10_buy_net": top10_buy,
            "top10_sell_net": top10_sell,
            "top10_balance_ratio": t10_ratio,
        }
    return out


def bulk_trust_metrics(
    db: Session,
    as_of: date,
    sessions: int = 10,
    strict_recency: bool = False,
    *,
    max_stale_sessions: int = 3,
) -> dict[str, dict[str, Any]]:
    """Return investment-trust net lots, continuity, net/volume ratios, and freshness."""
    as_of_d = _to_date(as_of)
    start = _safe_date_minus(as_of_d, _calendar_window(max(10, sessions)))
    rows = db.execute(
        text(
            """
            SELECT i.stock_id, i.date,
                   SUM(CASE WHEN typeof(i.buy) IN ('integer', 'real') AND ABS(i.buy) < 9e999 THEN i.buy ELSE 0 END) AS buy,
                   SUM(CASE WHEN typeof(i.sell) IN ('integer', 'real') AND ABS(i.sell) < 9e999 THEN i.sell ELSE 0 END) AS sell,
                   MAX(CASE WHEN typeof(k.volume) IN ('integer', 'real') AND k.volume > 0 AND k.volume < 9e999 THEN k.volume ELSE NULL END) AS volume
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
            "ed": as_of_d.isoformat(),
            "sd": start.isoformat(),
        },
    ).fetchall()
    if not rows:
        return {}
    market_dates = _recent_market_trading_dates(db, as_of_d, limit=max(30, int(max_stale_sessions) + 10))
    df = pd.DataFrame(rows, columns=["stock_id", "date", "buy", "sell", "volume"])
    df["stock_id"] = df["stock_id"].astype(str)
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    df = df.dropna(subset=["date"])
    buy_s = pd.to_numeric(df["buy"], errors="coerce")
    sell_s = pd.to_numeric(df["sell"], errors="coerce")
    buy_clean = buy_s.where(np.isfinite(buy_s), 0.0)
    sell_clean = sell_s.where(np.isfinite(sell_s), 0.0)
    net_lots_s = (buy_clean - sell_clean) / 1000.0
    df["net_lots"] = net_lots_s.where(np.isfinite(net_lots_s), 0.0)
    vol_s = pd.to_numeric(df["volume"], errors="coerce")
    df["volume"] = vol_s.where(np.isfinite(vol_s) & (vol_s > 0.0), np.nan)
    out: dict[str, dict[str, Any]] = {}
    max_stale = max(0, int(max_stale_sessions))
    for sid, group in df.groupby("stock_id", sort=False):
        group = group.sort_values("date").tail(max(2, sessions))
        if group.empty:
            continue
        last = group.iloc[-1]
        last_d = pd.Timestamp(last["date"]).date()
        sessions_behind = _trading_sessions_behind(last_d, as_of_d, market_dates)
        is_fresh = sessions_behind <= max_stale
        if strict_recency and (last_d != as_of_d or not is_fresh):
            continue
        consecutive = 0
        for value in reversed(group["net_lots"].tolist()):
            fv = float(value)
            if math.isfinite(fv) and fv > 0:
                consecutive += 1
            else:
                break
        last_two = group.tail(2)
        with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
            last_two_volume = float(last_two["volume"].fillna(0.0).sum())
        if not math.isfinite(last_two_volume) or last_two_volume <= 0.0:
            last_two_volume = 0.0
        latest_volume = float(last["volume"]) if pd.notna(last["volume"]) else 0.0
        if not math.isfinite(latest_volume) or latest_volume <= 0.0:
            latest_volume = 0.0
        net_1d = float(last["net_lots"])
        if not math.isfinite(net_1d):
            net_1d = 0.0
        with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
            net_2d = float(last_two["net_lots"].sum())
        if not math.isfinite(net_2d):
            net_2d = 0.0
        with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
            r1 = (net_1d / latest_volume * 100.0) if latest_volume > 0 else None
            r2 = (net_2d / last_two_volume * 100.0) if (len(last_two) >= 2 and last_two_volume > 0) else None
        r1_clean = float(r1) if r1 is not None and math.isfinite(r1) else None
        r2_clean = float(r2) if r2 is not None and math.isfinite(r2) else None
        last_iso = last_d.isoformat()
        out[str(sid)] = {
            "available": True,
            "as_of": last_iso,
            "trust_as_of": last_iso,
            "is_fresh": is_fresh,
            "stale_sessions": sessions_behind,
            "net_1d_lots": net_1d,
            "net_2d_lots": net_2d,
            "consecutive_buy_days": consecutive,
            "two_day_buy": bool(len(last_two) >= 2 and (last_two["net_lots"] > 0).all()),
            "ratio_1d_pct": r1_clean,
            "ratio_2d_pct": r2_clean,
            "trust_2d_vol_pct": r2_clean,
        }
    return out


def bulk_institutional_5d_net(
    db: Session,
    as_of: date,
    *,
    max_stale_sessions: int = 3,
) -> dict[str, dict[str, Any]]:
    """Return Foreign+Trust 5d and 20d net lots and volume-normalized percentages.

    ``institutional_daily.buy/sell`` are stored in shares and divided by 1000.0 once.
    """
    as_of_d = _to_date(as_of)
    start = _safe_date_minus(as_of_d, _calendar_window(20))
    rows = db.execute(
        text(
            """
            SELECT stock_id, date, name,
                   SUM(CASE WHEN typeof(buy) IN ('integer', 'real') AND ABS(buy) < 9e999 THEN buy ELSE 0 END) AS buy,
                   SUM(CASE WHEN typeof(sell) IN ('integer', 'real') AND ABS(sell) < 9e999 THEN sell ELSE 0 END) AS sell
            FROM institutional_daily
            WHERE name IN (:f, :t) AND date <= :ed AND date > :sd
            GROUP BY stock_id, date, name
            ORDER BY stock_id, date
            """
        ),
        {"f": FOREIGN, "t": TRUST, "ed": as_of_d.isoformat(), "sd": start.isoformat()},
    ).fetchall()
    if not rows:
        return {}
    market_dates = _recent_market_trading_dates(db, as_of_d, limit=max(30, int(max_stale_sessions) + 10))
    vol_map: dict[tuple[str, str], float] = {}
    try:
        vrows = db.execute(
            text(
                """
                SELECT stock_id, date, volume
                FROM kline_technical
                WHERE date <= :ed AND date > :sd
                  AND volume IS NOT NULL AND typeof(volume) IN ('integer', 'real')
                  AND volume > 0 AND volume < 9e999
                """
            ),
            {"ed": as_of_d.isoformat(), "sd": start.isoformat()},
        ).fetchall()
        for r in vrows:
            if not r or r[0] is None or r[1] is None or r[2] is None:
                continue
            try:
                vf = float(r[2])
            except (TypeError, ValueError):
                continue
            if math.isfinite(vf) and vf > 0.0:
                vol_map[(str(r[0]), str(r[1])[:10])] = vf
    except Exception:
        vol_map = {}

    df = pd.DataFrame(rows, columns=["stock_id", "date", "name", "buy", "sell"])
    df["stock_id"] = df["stock_id"].astype(str)
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    df = df.dropna(subset=["date"])
    buy_s = pd.to_numeric(df["buy"], errors="coerce")
    sell_s = pd.to_numeric(df["sell"], errors="coerce")
    buy_c = buy_s.where(np.isfinite(buy_s), 0.0)
    sell_c = sell_s.where(np.isfinite(sell_s), 0.0)
    with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
        # institutional_daily is in shares; convert to board lots once.
        net_s = (buy_c - sell_c) / 1000.0
    df["net_lots"] = net_s.where(np.isfinite(net_s), 0.0)
    df["foreign_lots"] = np.where(df["name"] == FOREIGN, df["net_lots"], 0.0)
    df["trust_lots"] = np.where(df["name"] == TRUST, df["net_lots"], 0.0)
    daily = df.groupby(["stock_id", "date"], as_index=False)[
        ["net_lots", "foreign_lots", "trust_lots"]
    ].sum()

    max_stale = max(0, int(max_stale_sessions))
    out: dict[str, dict[str, Any]] = {}
    for sid, g in daily.groupby("stock_id", sort=False):
        g = g.sort_values("date")
        if g.empty:
            continue
        last_d = pd.Timestamp(g["date"].iloc[-1]).date()
        sessions_behind = _trading_sessions_behind(last_d, as_of_d, market_dates)
        is_fresh = sessions_behind <= max_stale
        tail5 = g.tail(5)
        tail20 = g.tail(20)
        with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
            f5 = float(tail5["foreign_lots"].sum())
            t5 = float(tail5["trust_lots"].sum())
            i5 = float(tail5["net_lots"].sum())
            i20 = float(tail20["net_lots"].sum())
            vol5 = sum(
                vol_map.get((str(sid), str(pd.Timestamp(dt).date())), 0.0)
                for dt in tail5["date"].tolist()
            )
            vol20 = sum(
                vol_map.get((str(sid), str(pd.Timestamp(dt).date())), 0.0)
                for dt in tail20["date"].tolist()
            )
        f5_c = f5 if math.isfinite(f5) else 0.0
        t5_c = t5 if math.isfinite(t5) else 0.0
        i5_c = i5 if math.isfinite(i5) else 0.0
        i20_c = i20 if math.isfinite(i20) else 0.0
        pct5: float | None = None
        if math.isfinite(vol5) and vol5 > 0.0:
            raw_p5 = i5_c / vol5 * 100.0
            if math.isfinite(raw_p5):
                pct5 = float(raw_p5)
        pct20: float | None = None
        if math.isfinite(vol20) and vol20 > 0.0:
            raw_p20 = i20_c / vol20 * 100.0
            if math.isfinite(raw_p20):
                pct20 = float(raw_p20)
        out[str(sid)] = {
            "inst_5d_net_lots": i5_c,
            "foreign_5d_lots": f5_c,
            "trust_5d_lots": t5_c,
            "inst_5d_vol_pct": pct5,
            "inst_20d_net_lots": i20_c,
            "inst_20d_vol_pct": pct20,
            "as_of": last_d.isoformat(),
            "is_fresh": is_fresh,
            "stale_sessions": sessions_behind,
        }
    return out


def bulk_custodian_structure(
    db: Session,
    as_of: date,
    strict_pit: bool = False,
    *,
    max_stale_days: int | None = MAX_TDCC_STALE_DAYS,
) -> dict[str, dict[str, Any]]:
    """Compare the latest two TDCC snapshots without using future publications.

    Levels 1-5 are treated as small-holder accounts and levels 15-16 as large
    holdings. The exact buckets and snapshot dates are returned for disclosure.
    When strict_pit=True, excludes same-day (date == as_of) TDCC snapshots
    because Friday TDCC releases publish post-close / Saturday.
    Snapshots older than ``max_stale_days`` calendar days from ``as_of`` are marked
    ``tdcc_stale=True`` with directional changes set to ``None`` (unknown).
    """
    as_of_d = _to_date(as_of)
    as_of_iso = as_of_d.isoformat()
    date_op = "<" if strict_pit else "<="
    rows = db.execute(
        text(
            f"""
            WITH ranked_dates AS (
              SELECT stock_id, date,
                     ROW_NUMBER() OVER (PARTITION BY stock_id ORDER BY date DESC) AS rn
              FROM (
                SELECT DISTINCT stock_id, date
                FROM custodian_shareholders
                WHERE date {date_op} :ed AND holding_shares_level != '17'
              ) d
            )
            SELECT c.stock_id, c.date, c.holding_shares_level, c.people, c.percent
            FROM custodian_shareholders c
            JOIN ranked_dates r ON r.stock_id = c.stock_id AND r.date = c.date
            WHERE r.rn <= 2 AND c.holding_shares_level != '17'
            ORDER BY c.stock_id, c.date
            """
        ),
        {"ed": as_of_iso},
    ).fetchall()
    if not rows:
        return {}
    df = pd.DataFrame(rows, columns=["stock_id", "date", "level", "people", "percent"])
    df["stock_id"] = df["stock_id"].astype(str)
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    df = df.dropna(subset=["date"])
    df["level"] = df["level"].astype(str)
    people_s = pd.to_numeric(df["people"], errors="coerce")
    df["people"] = people_s.where(np.isfinite(people_s), 0.0)
    pct_s = pd.to_numeric(df["percent"], errors="coerce")
    df["percent"] = pct_s.where(np.isfinite(pct_s), 0.0)
    out: dict[str, dict[str, Any]] = {}
    for sid, group in df.groupby("stock_id", sort=False):
        dates = sorted(group["date"].dropna().unique())[-2:]
        if not dates:
            continue
        snapshots: list[dict[str, Any]] = []
        for snap_date in dates:
            snap = group[group["date"] == snap_date]
            small = snap[snap["level"].isin({"1", "2", "3", "4", "5"})]
            large = snap[snap["level"].isin({"15", "16"})]
            with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
                sp = float(small["people"].sum())
                spct = float(small["percent"].sum())
                lpct = float(large["percent"].sum())
            snapshots.append(
                {
                    "date": str(pd.Timestamp(snap_date).date()),
                    "small_people": sp if math.isfinite(sp) else 0.0,
                    "small_percent": spct if math.isfinite(spct) else 0.0,
                    "large_percent": lpct if math.isfinite(lpct) else 0.0,
                }
            )
        current = snapshots[-1]
        previous = snapshots[-2] if len(snapshots) >= 2 else None
        cur_d = _to_date(current["date"])
        stale_days = max(0, (as_of_d - cur_d).days)
        tdcc_stale = bool(max_stale_days is not None and stale_days > int(max_stale_days))
        cur_sp = current["small_people"]
        prev_sp = previous["small_people"] if previous else None
        delta_sp = (cur_sp - prev_sp) if (previous is not None and not tdcc_stale and prev_sp is not None) else None
        delta_spct = (
            current["small_percent"] - previous["small_percent"]
            if (previous is not None and not tdcc_stale)
            else None
        )
        delta_lpct = (
            current["large_percent"] - previous["large_percent"]
            if (previous is not None and not tdcc_stale)
            else None
        )
        clean_delta_sp = int(delta_sp) if delta_sp is not None and math.isfinite(delta_sp) else None
        clean_delta_spct = (
            float(delta_spct) if delta_spct is not None and math.isfinite(delta_spct) else None
        )
        clean_delta_lpct = (
            float(delta_lpct) if delta_lpct is not None and math.isfinite(delta_lpct) else None
        )
        if tdcc_stale or previous is None:
            retail_selling: bool | None = None
            retail_buying: bool | None = None
        else:
            retail_selling = bool(clean_delta_sp < 0) if clean_delta_sp is not None else None
            retail_buying = (
                bool((clean_delta_sp or 0) > 0 or (clean_delta_spct or 0.0) > 0.0)
                if (clean_delta_sp is not None or clean_delta_spct is not None)
                else None
            )
        out[str(sid)] = {
            "available": (previous is not None) and (not tdcc_stale),
            "as_of": current["date"],
            "tdcc_date": current["date"],
            "previous_date": previous["date"] if previous else None,
            "tdcc_stale": tdcc_stale,
            "stale_days": stale_days,
            "small_people": int(cur_sp) if math.isfinite(cur_sp) else 0,
            "small_people_change": clean_delta_sp,
            "small_percent": current["small_percent"],
            "small_percent_change": clean_delta_spct,
            "large_percent": current["large_percent"],
            "large_percent_change": clean_delta_lpct,
            "retail_selling": retail_selling,
            "retail_buying": retail_buying,
        }
    return out


def bulk_custodian_change(
    db: Session,
    as_of: date,
    strict_pit: bool = False,
    *,
    max_stale_days: int | None = MAX_TDCC_STALE_DAYS,
) -> dict[str, dict[str, Any]]:
    """Return 1-period (2-snapshot) TDCC level-17 total-account change with staleness guard.

    Matches ``chip_strength.custodian_change_summary`` and ``bulk_custodian_structure``.
    Snapshots older than ``max_stale_days`` calendar days from ``as_of`` set ``tdcc_stale=True``
    and ``delta=None`` so stale TDCC data never votes in live screens or confirmations.
    """
    as_of_d = _to_date(as_of)
    as_of_iso = as_of_d.isoformat()
    date_op = "<" if strict_pit else "<="
    rows = db.execute(
        text(
            f"""
            WITH ranked AS (
              SELECT stock_id, date, people,
                     ROW_NUMBER() OVER (PARTITION BY stock_id ORDER BY date DESC) AS rn
              FROM custodian_shareholders
              WHERE holding_shares_level = '17'
                AND date {date_op} :ed
                AND people IS NOT NULL
                AND typeof(people) IN ('integer', 'real')
                AND ABS(people) < 9e999
            )
            SELECT stock_id, date, people
            FROM ranked
            WHERE rn <= 2
            ORDER BY stock_id, date DESC
            """
        ),
        {"ed": as_of_iso},
    ).fetchall()
    out: dict[str, dict[str, Any]] = {}
    if not rows:
        return out
    df = pd.DataFrame(rows, columns=["stock_id", "date", "people"])
    df["stock_id"] = df["stock_id"].astype(str)
    df["people"] = pd.to_numeric(df["people"], errors="coerce")
    df = df[np.isfinite(df["people"].to_numpy(dtype=np.float64))]
    for sid, g in df.groupby("stock_id", sort=False):
        g = g.head(2)
        if g.empty:
            continue
        tdcc_date = str(g.iloc[0]["date"])[:10]
        prev_date = str(g.iloc[-1]["date"])[:10] if len(g) >= 2 else None
        try:
            cur_d = _to_date(tdcc_date)
            stale_days: int | None = max(0, (as_of_d - cur_d).days)
        except Exception:
            stale_days = None
        tdcc_stale = bool(
            max_stale_days is not None
            and stale_days is not None
            and stale_days > int(max_stale_days)
        )
        p0 = float(g.iloc[0]["people"])
        people = int(p0) if math.isfinite(p0) else None
        delta: float | None = None
        if not tdcc_stale and len(g) >= 2:
            p_prev = float(g.iloc[-1]["people"])
            if math.isfinite(p0) and math.isfinite(p_prev):
                raw_delta = float(p0 - p_prev)
                delta = raw_delta if math.isfinite(raw_delta) else None
        decreasing = (bool(delta < 0) if delta is not None else None) if not tdcc_stale else None
        out[str(sid)] = {
            "people": people,
            "delta": delta,
            "tdcc_date": tdcc_date,
            "previous_date": prev_date,
            "tdcc_stale": tdcc_stale,
            "stale_days": stale_days,
            "custodian_accounts_decreasing": decreasing,
        }
    return out


def bulk_price_change_pct(
    db: Session,
    as_of: date,
    lookback: int,
    strict_recency: bool = False,
) -> dict[str, float | None]:
    as_of_d = _to_date(as_of)
    start = _safe_date_minus(as_of_d, _calendar_window(lookback))
    ohlc_cols = _kline_ohlc_cols(db)
    ohlc_select = (", " + ", ".join(ohlc_cols)) if ohlc_cols else ""
    ohlc_clause = _kline_ohlc_positive_clause(ohlc_cols)
    rows = db.execute(
        text(
            f"""
            SELECT stock_id, date, close, volume{ohlc_select}
            FROM kline_technical
            WHERE date <= :ed AND date > :sd
              AND close IS NOT NULL AND close > 0
              AND volume IS NOT NULL AND volume > 0{ohlc_clause}
            ORDER BY stock_id, date
            """
        ),
        {"ed": as_of_d.isoformat(), "sd": start.isoformat()},
    ).fetchall()
    out: dict[str, float | None] = {}
    if not rows:
        return out
    df = pd.DataFrame(rows, columns=["stock_id", "date", "close", "volume", *ohlc_cols])
    df["stock_id"] = df["stock_id"].astype(str)
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    for c in ("close", "volume", *ohlc_cols):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    valid = df["date"].notna().to_numpy()
    for c in ("close", "volume", *ohlc_cols):
        arr = df[c].to_numpy(dtype=np.float64, na_value=np.nan)
        valid = valid & np.isfinite(arr) & (arr > 0)
    df = df.loc[valid]
    for sid, g in df.groupby("stock_id", sort=False):
        g = g.sort_values("date").tail(lookback + 1)
        if len(g) < 2:
            out[str(sid)] = None
            continue
        if strict_recency and _to_date(g["date"].iloc[-1]) != as_of_d:
            out[str(sid)] = None
            continue
        old_c, new_c = float(g["close"].iloc[0]), float(g["close"].iloc[-1])
        if math.isfinite(old_c) and math.isfinite(new_c) and old_c > 0:
            pct = float((new_c - old_c) / old_c * 100.0)
            out[str(sid)] = pct if math.isfinite(pct) else None
        else:
            out[str(sid)] = None
    return out


def bulk_foreign_trust_series(
    db: Session,
    as_of: date,
    n_days: int = 15,
    strict_recency: bool = False,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    as_of_d = _to_date(as_of)
    start = _safe_date_minus(as_of_d, _calendar_window(n_days))
    rows = db.execute(
        text(
            """
            SELECT stock_id, date, name, buy, sell
            FROM institutional_daily
            WHERE date <= :ed AND date > :sd
            ORDER BY stock_id, date
            """
        ),
        {"ed": as_of_d.isoformat(), "sd": start.isoformat()},
    ).fetchall()
    empty = pd.DataFrame(columns=["stock_id", "date", "net"])
    if not rows:
        return empty, empty
    df = pd.DataFrame(rows, columns=["stock_id", "date", "name", "buy", "sell"])
    df["stock_id"] = df["stock_id"].astype(str)
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    df = df.dropna(subset=["date"])
    buy_s = pd.to_numeric(df["buy"], errors="coerce")
    sell_s = pd.to_numeric(df["sell"], errors="coerce")
    df["buy"] = buy_s.where(np.isfinite(buy_s), 0.0)
    df["sell"] = sell_s.where(np.isfinite(sell_s), 0.0)
    with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
        net_s = (df["buy"] - df["sell"]) / 1000.0
        df["net"] = net_s.where(np.isfinite(net_s), 0.0)
        fdf = df[df["name"] == FOREIGN].groupby(["stock_id", "date"], as_index=False)["net"].sum()
        tdf = df[df["name"] == TRUST].groupby(["stock_id", "date"], as_index=False)["net"].sum()
    if not fdf.empty:
        fdf["net"] = fdf["net"].where(np.isfinite(fdf["net"]), 0.0)
    if not tdf.empty:
        tdf["net"] = tdf["net"].where(np.isfinite(tdf["net"]), 0.0)
    if strict_recency:
        as_of_ts = pd.Timestamp(as_of_d)
        if not fdf.empty:
            latest_f = fdf.groupby("stock_id")["date"].max()
            valid_f = set(latest_f[latest_f == as_of_ts].index)
            fdf = fdf[fdf["stock_id"].isin(valid_f)].copy()
        if not tdf.empty:
            latest_t = tdf.groupby("stock_id")["date"].max()
            valid_t = set(latest_t[latest_t == as_of_ts].index)
            tdf = tdf[tdf["stock_id"].isin(valid_t)].copy()
    return fdf, tdf


def bulk_kd_cross(
    db: Session,
    as_of: date,
    strict_recency: bool = False,
) -> dict[str, str | None]:
    as_of_d = _to_date(as_of)
    start = _safe_date_minus(as_of_d, max(30, _calendar_window(10)))
    ohlc_cols = _kline_ohlc_cols(db)
    ohlc_select = (", " + ", ".join(ohlc_cols)) if ohlc_cols else ""
    ohlc_clause = _kline_ohlc_positive_clause(ohlc_cols)
    rows = db.execute(
        text(
            f"""
            SELECT stock_id, date, kd_k, kd_d, close, volume{ohlc_select}
            FROM kline_technical
            WHERE date <= :ed AND date > :sd
              AND close IS NOT NULL AND close > 0
              AND volume IS NOT NULL AND volume > 0{ohlc_clause}
            ORDER BY stock_id, date
            """
        ),
        {"ed": as_of_d.isoformat(), "sd": start.isoformat()},
    ).fetchall()
    out: dict[str, str | None] = {}
    if not rows:
        return out
    df = pd.DataFrame(rows, columns=["stock_id", "date", "k", "d", "close", "volume", *ohlc_cols])
    df["stock_id"] = df["stock_id"].astype(str)
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    for c in ("k", "d", "close", "volume", *ohlc_cols):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    valid = df["date"].notna().to_numpy()
    for c in ("close", "volume", *ohlc_cols):
        arr = df[c].to_numpy(dtype=np.float64, na_value=np.nan)
        valid = valid & np.isfinite(arr) & (arr > 0)
    df = df.loc[valid].copy()
    for c in ("k", "d"):
        arr = df[c].to_numpy(dtype=np.float64, na_value=np.nan)
        df[c] = np.where(np.isfinite(arr), arr, np.nan)
    for sid, g in df.groupby("stock_id", sort=False):
        g = g.dropna(subset=["k", "d"]).sort_values("date")
        if len(g) < 2:
            out[str(sid)] = None
            continue
        if strict_recency and _to_date(g.iloc[-1]["date"]) != as_of_d:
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
