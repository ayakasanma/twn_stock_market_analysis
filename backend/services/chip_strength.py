# backend/services/chip_strength.py - 籌碼強弱評估（集中度、動能、健康度）
from __future__ import annotations

from datetime import date, datetime
from typing import Any, Optional

from sqlalchemy import text
from sqlalchemy.orm import Session


from backend.services.screening_bulk import MAX_TDCC_STALE_DAYS


def _to_iso(value: date | datetime | str) -> str:
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value)[:10]


def _to_date(value: date | datetime | str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _kline_dates_desc(db: Session, stock_id: str, end: date, limit: int) -> list[date]:
    rows = db.execute(
        text("""
            SELECT date FROM kline_technical
            WHERE stock_id = :sid AND date <= :ed
              AND close IS NOT NULL AND close > 0
              AND volume IS NOT NULL AND volume > 0
            ORDER BY date DESC
            LIMIT :n
        """),
        {"sid": stock_id, "ed": _to_iso(end), "n": limit},
    ).fetchall()
    return [_to_date(r[0]) for r in rows if r and r[0] is not None]


def _ratio_from_lots_and_volume(net_lots: float, vol_lots: int) -> Optional[float]:
    """將已統一為張的淨額與成交量轉成百分比。"""
    if vol_lots <= 0:
        return None
    return float(net_lots) / float(vol_lots) * 100.0


def main_force_ratio_institutional(db: Session, stock_id: str, as_of: date) -> Optional[float]:
    """主力買賣超比（法人代理）：當日法人淨買超（股÷1000轉張）/ 總成交量（張）* 100%"""
    d_iso = _to_iso(as_of)
    vol_row = db.execute(
        text("""
            SELECT volume FROM kline_technical
            WHERE stock_id = :sid AND date = :d
              AND close IS NOT NULL AND close > 0
              AND volume IS NOT NULL AND volume > 0
        """),
        {"sid": stock_id, "d": d_iso},
    ).fetchone()
    if not vol_row or not vol_row[0]:
        return None
    vol = int(vol_row[0])
    rows = db.execute(
        text("""
            SELECT name, buy, sell FROM institutional_daily
            WHERE stock_id = :sid AND date = :d
        """),
        {"sid": stock_id, "d": d_iso},
    ).fetchall()
    if not rows:
        return None
    # institutional_daily stores shares; kline_technical.volume is in board lots.
    net_lots = sum((float(r[1] or 0) - float(r[2] or 0) for r in rows)) / 1000.0
    return _ratio_from_lots_and_volume(net_lots, vol)


def main_force_ratio_branch(db: Session, stock_id: str, as_of: date) -> Optional[float]:
    """分點淨額佔比：各券商 (買-賣) 合計（張）/ 當日總成交量（張）* 100%"""
    d_iso = _to_iso(as_of)
    vol_row = db.execute(
        text("""
            SELECT volume FROM kline_technical
            WHERE stock_id = :sid AND date = :d
              AND close IS NOT NULL AND close > 0
              AND volume IS NOT NULL AND volume > 0
        """),
        {"sid": stock_id, "d": d_iso},
    ).fetchone()
    if not vol_row or not vol_row[0]:
        return None
    vol = int(vol_row[0])
    row = db.execute(
        text("""
            SELECT COUNT(*), COALESCE(SUM(buy),0) - COALESCE(SUM(sell),0) AS net
            FROM daily_chip
            WHERE stock_id = :sid AND date = :d
        """),
        {"sid": stock_id, "d": d_iso},
    ).fetchone()
    if not row or int(row[0] or 0) <= 0 or row[1] is None or vol <= 0:
        return None
    # daily_chip.buy/sell is already stored in board lots; never divide by 1000.
    net_lots = float(row[1])
    return _ratio_from_lots_and_volume(net_lots, vol)


def resolve_main_force_ratio(
    db: Session, stock_id: str, as_of: date, lookback_trading_days: int = 15
) -> tuple[Optional[float], Optional[date], Optional[str]]:
    """優先當日法人（有實質進出）；否則當日分點；再逐交易日向前找第一筆有值者。"""
    krows = db.execute(
        text("""
            SELECT date, volume FROM kline_technical
            WHERE stock_id = :sid AND date <= :ed
              AND close IS NOT NULL AND close > 0
              AND volume IS NOT NULL AND volume > 0
            ORDER BY date DESC
            LIMIT :n
        """),
        {"sid": stock_id, "ed": _to_iso(as_of), "n": max(1, int(lookback_trading_days))},
    ).fetchall()
    if not krows:
        return None, None, None
    ordered_dates = [(_to_iso(r[0]), _to_date(r[0]), int(r[1])) for r in krows if r and r[0] is not None and r[1]]
    if not ordered_dates:
        return None, None, None
    min_d = ordered_dates[-1][0]
    max_d = ordered_dates[0][0]

    inst_rows = db.execute(
        text("""
            SELECT date,
                   SUM(COALESCE(buy, 0) - COALESCE(sell, 0)) AS net,
                   SUM(ABS(COALESCE(buy, 0)) + ABS(COALESCE(sell, 0))) AS gross
            FROM institutional_daily
            WHERE stock_id = :sid AND date BETWEEN :sd AND :ed
            GROUP BY date
        """),
        {"sid": stock_id, "sd": min_d, "ed": max_d},
    ).fetchall()
    inst_map = {_to_iso(r[0]): float(r[1] or 0.0) / 1000.0 for r in inst_rows if r and r[0] is not None}
    inst_gross = {_to_iso(r[0]): float(r[2] or 0.0) for r in inst_rows if r and r[0] is not None}

    branch_rows = db.execute(
        text("""
            SELECT date, SUM(COALESCE(buy, 0) - COALESCE(sell, 0)) AS net
            FROM daily_chip
            WHERE stock_id = :sid AND date BETWEEN :sd AND :ed
            GROUP BY date
        """),
        {"sid": stock_id, "sd": min_d, "ed": max_d},
    ).fetchall()
    branch_map = {_to_iso(r[0]): float(r[1] or 0.0) for r in branch_rows if r and r[0] is not None}

    # Walk newest -> oldest day-by-day: on each session prefer non-zero institutional flow,
    # then branch flow, then zero-activity institutional row so fresh branch data is never
    # shadowed by a stale or all-zero institutional row.
    for d_iso, d_obj, vol in ordered_dates:
        has_inst = d_iso in inst_map
        has_branch = d_iso in branch_map
        if has_inst and (inst_gross.get(d_iso, 0.0) > 0.0 or not has_branch):
            ratio = _ratio_from_lots_and_volume(inst_map[d_iso], vol)
            if ratio is not None:
                return ratio, d_obj, "institutional"
        if has_branch:
            ratio = _ratio_from_lots_and_volume(branch_map[d_iso], vol)
            if ratio is not None:
                return ratio, d_obj, "branch"
    return None, None, None


def main_force_ratio(db: Session, stock_id: str, as_of: date) -> Optional[float]:
    """相容舊邏輯：僅當日法人分母比（舊 API 行為，可能為 None）。"""
    return main_force_ratio_institutional(db, stock_id, as_of)


def custodian_change_rate(
    db: Session,
    stock_id: str,
    as_of: date,
    weeks: int = 1,
    *,
    max_stale_days: int | None = MAX_TDCC_STALE_DAYS,
) -> Optional[float]:
    """集保戶數變化率 %。(本期-上期)/上期*100；逾期快照回傳 None。"""
    summary = custodian_change_summary(
        db,
        stock_id,
        as_of,
        weeks=weeks,
        max_stale_days=max_stale_days,
    )
    return summary["change_rate_pct"]


def custodian_change_summary(
    db: Session,
    stock_id: str,
    as_of: date,
    *,
    weeks: int = 1,
    max_stale_days: int | None = MAX_TDCC_STALE_DAYS,
) -> dict[str, Any]:
    """回傳最近兩期（或 weeks 期）集保總戶數與日期；超過逾期上限時標註 tdcc_stale 且不輸出變化率。"""
    as_of_d = _to_date(as_of)
    limit_n = max(2, int(weeks) + 1)
    rows = db.execute(
        text("""
            SELECT date, people AS total FROM custodian_shareholders
            WHERE stock_id = :sid AND holding_shares_level = '17' AND date <= :ed
            ORDER BY date DESC LIMIT :n
        """),
        {"sid": stock_id, "ed": as_of_d.isoformat(), "n": limit_n},
    ).fetchall()
    current_date = str(rows[0][0])[:10] if rows else None
    current_people = int(rows[0][1]) if rows and rows[0][1] is not None else None
    previous_date = str(rows[-1][0])[:10] if len(rows) >= 2 else None
    previous_people = int(rows[-1][1]) if len(rows) >= 2 and rows[-1][1] is not None else None

    stale_days: int | None = None
    if current_date:
        try:
            stale_days = max(0, (as_of_d - _to_date(current_date)).days)
        except Exception:
            stale_days = None
    tdcc_stale = bool(
        max_stale_days is not None
        and stale_days is not None
        and stale_days > int(max_stale_days)
    )

    change_people: int | None = None
    change_rate: float | None = None
    if not tdcc_stale and current_people is not None and previous_people is not None:
        change_people = current_people - previous_people
        if previous_people > 0:
            change_rate = change_people / previous_people * 100.0
    return {
        "current_date": current_date,
        "tdcc_date": current_date,
        "current_people": current_people,
        "previous_date": previous_date,
        "previous_people": previous_people,
        "change_people": change_people,
        "change_rate_pct": change_rate,
        "snapshot_count": len(rows),
        "tdcc_stale": tdcc_stale,
        "stale_days": stale_days,
    }


def profit_ratio(db: Session, stock_id: str, as_of: date, lookback: int = 20) -> Optional[float]:
    """獲利比率：(當前價 - 近 lookback 日市場量加權均價) / 均價 * 100%。"""
    d_iso = _to_iso(as_of)
    rows = db.execute(
        text("""
            SELECT date, open, high, low, close, volume FROM kline_technical
            WHERE stock_id = :sid AND date <= :ed
              AND high IS NOT NULL AND low IS NOT NULL AND close IS NOT NULL
              AND high > 0 AND low > 0 AND close > 0
              AND volume IS NOT NULL AND volume > 0
            ORDER BY date DESC LIMIT :n
        """),
        {"sid": stock_id, "ed": d_iso, "n": lookback},
    ).fetchall()
    if not rows:
        return None
    vwap = 0.0
    total_v = 0
    for r in rows:
        typical = (float(r[2]) + float(r[3]) + float(r[4])) / 3.0 if (r[2] and r[3] and r[4]) else float(r[4])
        vol = int(r[5] or 0)
        vwap += typical * vol
        total_v += vol
    if total_v <= 0:
        return None
    cost = vwap / total_v
    if cost <= 0:
        return None
    latest_close = float(rows[0][4]) if rows[0][4] else 0.0
    if latest_close <= 0:
        return None
    return (latest_close - cost) / cost * 100.0


def chip_strength_summary(db: Session, stock_id: str, as_of: date) -> dict:
    """籌碼強弱摘要。主力比會自動回補至最近一筆法人或分點資料日；逾期集保不參與判讀。"""
    m_pct, m_date, m_src = resolve_main_force_ratio(db, stock_id, as_of)
    custodian = custodian_change_summary(db, stock_id, as_of)
    return {
        "stock_id": stock_id,
        "as_of": _to_iso(as_of),
        "main_force_ratio_pct": m_pct,
        "main_force_ratio_date": str(m_date) if m_date else None,
        "main_force_ratio_source": m_src,
        "custodian_change_rate_pct": custodian["change_rate_pct"],
        "custodian_stale": custodian["tdcc_stale"],
        "custodian": custodian,
        "profit_ratio_pct": profit_ratio(db, stock_id, as_of),
    }


def chip_strength_series(
    db: Session,
    stock_id: str,
    end_date: date,
    days: int = 20,
    *,
    max_stale_days: int | None = MAX_TDCC_STALE_DAYS,
) -> dict[str, Any]:
    """近 N 個交易日的籌碼指標走勢（用於圖表）。當日無法人則以分點淨額佔比。

    以 4 次範圍查詢取代逐日 N+1 查詢，維持與逐日計算完全相同的數值結果。
    """
    target_days = max(1, min(int(days), 120))
    fetch_kline = target_days + 25
    end_iso = _to_iso(end_date)

    krows = db.execute(
        text("""
            SELECT date, high, low, close, volume
            FROM kline_technical
            WHERE stock_id = :sid AND date <= :ed
              AND high IS NOT NULL AND low IS NOT NULL AND close IS NOT NULL
              AND high > 0 AND low > 0 AND close > 0
              AND volume IS NOT NULL AND volume > 0
            ORDER BY date DESC
            LIMIT :n
        """),
        {"sid": stock_id, "ed": end_iso, "n": fetch_kline},
    ).fetchall()
    if not krows:
        return {
            "stock_id": stock_id,
            "end_date": end_iso,
            "count": 0,
            "items": [],
        }

    # Chronological ascending order for rolling VWAP and date slicing.
    bars = [
        (
            _to_iso(r[0]),
            float(r[1]),
            float(r[2]),
            float(r[3]),
            int(r[4]),
        )
        for r in reversed(krows)
        if r and r[0] is not None
    ]
    start_idx = max(0, len(bars) - target_days)
    target_bars = bars[start_idx:]
    min_d = target_bars[0][0]
    max_d = target_bars[-1][0]

    inst_rows = db.execute(
        text("""
            SELECT date,
                   SUM(COALESCE(buy, 0) - COALESCE(sell, 0)) AS net,
                   SUM(ABS(COALESCE(buy, 0)) + ABS(COALESCE(sell, 0))) AS gross
            FROM institutional_daily
            WHERE stock_id = :sid AND date BETWEEN :sd AND :ed
            GROUP BY date
        """),
        {"sid": stock_id, "sd": min_d, "ed": max_d},
    ).fetchall()
    inst_map = {_to_iso(r[0]): float(r[1] or 0.0) / 1000.0 for r in inst_rows if r and r[0] is not None}
    inst_gross = {_to_iso(r[0]): float(r[2] or 0.0) for r in inst_rows if r and r[0] is not None}

    branch_rows = db.execute(
        text("""
            SELECT date, SUM(COALESCE(buy, 0) - COALESCE(sell, 0)) AS net
            FROM daily_chip
            WHERE stock_id = :sid AND date BETWEEN :sd AND :ed
            GROUP BY date
        """),
        {"sid": stock_id, "sd": min_d, "ed": max_d},
    ).fetchall()
    branch_map = {_to_iso(r[0]): float(r[1] or 0.0) for r in branch_rows if r and r[0] is not None}

    cust_rows = db.execute(
        text("""
            SELECT date, people
            FROM custodian_shareholders
            WHERE stock_id = :sid AND holding_shares_level = '17' AND date <= :ed
            ORDER BY date ASC
        """),
        {"sid": stock_id, "ed": max_d},
    ).fetchall()
    cust_points = [
        (_to_iso(r[0]), _to_date(r[0]), int(r[1]) if r[1] is not None else None)
        for r in cust_rows
        if r and r[0] is not None
    ]

    # Precompute typical*vol and vol prefix sums for O(1) 20-day VWAP per bar.
    n_bars = len(bars)
    pv_prefix = [0.0] * (n_bars + 1)
    v_prefix = [0] * (n_bars + 1)
    for idx, (_d, h, lo, c, v) in enumerate(bars):
        typical = (h + lo + c) / 3.0
        pv_prefix[idx + 1] = pv_prefix[idx] + typical * v
        v_prefix[idx + 1] = v_prefix[idx] + v

    items: list[dict[str, Any]] = []
    cust_ptr = -1
    cust_len = len(cust_points)
    for offset, (d_iso, _h, _lo, close_val, vol) in enumerate(target_bars):
        bar_idx = start_idx + offset
        has_inst = d_iso in inst_map
        has_branch = d_iso in branch_map
        if has_inst and (inst_gross.get(d_iso, 0.0) > 0.0 or not has_branch):
            m_pct = _ratio_from_lots_and_volume(inst_map[d_iso], vol)
            m_src = "institutional" if m_pct is not None else None
        elif has_branch:
            m_pct = _ratio_from_lots_and_volume(branch_map[d_iso], vol)
            m_src = "branch" if m_pct is not None else None
        else:
            m_pct, m_src = None, None

        win_start = max(0, bar_idx - 19)
        total_v = v_prefix[bar_idx + 1] - v_prefix[win_start]
        if total_v > 0:
            cost = (pv_prefix[bar_idx + 1] - pv_prefix[win_start]) / total_v
            p_ratio = ((close_val - cost) / cost * 100.0) if cost > 0 else None
        else:
            p_ratio = None

        while cust_ptr + 1 < cust_len and cust_points[cust_ptr + 1][0] <= d_iso:
            cust_ptr += 1
        cust_rate = None
        if cust_ptr >= 1:
            cur_d_obj = cust_points[cust_ptr][1]
            bar_d_obj = _to_date(d_iso)
            stale = (
                max_stale_days is not None
                and (bar_d_obj - cur_d_obj).days > int(max_stale_days)
            )
            if not stale:
                cur_p = cust_points[cust_ptr][2]
                prev_p = cust_points[cust_ptr - 1][2]
                if cur_p is not None and prev_p and prev_p > 0:
                    cust_rate = (cur_p - prev_p) / prev_p * 100.0

        items.append(
            {
                "date": d_iso,
                "main_force_ratio_pct": m_pct,
                "main_force_source": m_src,
                "profit_ratio_pct": p_ratio,
                "custodian_change_rate_pct": cust_rate,
            }
        )
    return {
        "stock_id": stock_id,
        "end_date": end_iso,
        "count": len(items),
        "items": items,
    }
