# backend/services/chip_strength.py - 籌碼強弱評估（集中度、動能、健康度）
from datetime import date, timedelta
from typing import Any, Optional
from sqlalchemy import text
from sqlalchemy.orm import Session


def _kline_dates_desc(db: Session, stock_id: str, end: date, limit: int) -> list[date]:
    rows = db.execute(
        text("""
            SELECT date FROM kline_technical
            WHERE stock_id = :sid AND date <= :ed
            ORDER BY date DESC
            LIMIT :n
        """),
        {"sid": stock_id, "ed": end, "n": limit},
    ).fetchall()
    return [r[0] for r in rows]


def _ratio_from_net_and_volume(net: float, vol: int) -> Optional[float]:
    """將淨額/成交量轉成百分比；若資料疑似股數單位，自動換算為張。"""
    if vol <= 0:
        return None
    ratio = net / vol * 100
    # 法人資料常為股數，成交量為張；比值過大時視為單位不一致，轉成張再算。
    if abs(ratio) > 100:
        ratio = (net / 1000.0) / vol * 100
    return ratio


def main_force_ratio_institutional(db: Session, stock_id: str, as_of: date) -> Optional[float]:
    """主力買賣超比（法人代理）：當日法人淨買超 / 總成交量 * 100%"""
    vol_row = db.execute(
        text("SELECT volume FROM kline_technical WHERE stock_id = :sid AND date = :d"),
        {"sid": stock_id, "d": as_of},
    ).fetchone()
    if not vol_row or not vol_row[0]:
        return None
    vol = int(vol_row[0])
    rows = db.execute(
        text("""
            SELECT name, buy, sell FROM institutional_daily
            WHERE stock_id = :sid AND date = :d
        """),
        {"sid": stock_id, "d": as_of},
    ).fetchall()
    if not rows:
        return None
    net = sum((r[1] - r[2] for r in rows))
    return _ratio_from_net_and_volume(net, vol)


def main_force_ratio_branch(db: Session, stock_id: str, as_of: date) -> Optional[float]:
    """分點淨額佔比：各券商 (買-賣) 合計 / 當日總成交量 * 100%（櫃買 CSV / 永豐匯入）"""
    vol_row = db.execute(
        text("SELECT volume FROM kline_technical WHERE stock_id = :sid AND date = :d"),
        {"sid": stock_id, "d": as_of},
    ).fetchone()
    if not vol_row or not vol_row[0]:
        return None
    vol = int(vol_row[0])
    n_row = db.execute(
        text("SELECT COUNT(*) FROM daily_chip WHERE stock_id = :sid AND date = :d"),
        {"sid": stock_id, "d": as_of},
    ).fetchone()
    if not n_row or int(n_row[0] or 0) <= 0:
        return None
    row = db.execute(
        text("""
            SELECT COALESCE(SUM(buy),0) - COALESCE(SUM(sell),0) AS net
            FROM daily_chip
            WHERE stock_id = :sid AND date = :d
        """),
        {"sid": stock_id, "d": as_of},
    ).fetchone()
    if not row or row[0] is None or vol <= 0:
        return None
    net = int(row[0])
    return _ratio_from_net_and_volume(net, vol)


def resolve_main_force_ratio(
    db: Session, stock_id: str, as_of: date, lookback_trading_days: int = 15
) -> tuple[Optional[float], Optional[date], Optional[str]]:
    """優先當日法人；否則分點；再向前若干交易日內找第一筆有值者。"""
    dates = _kline_dates_desc(db, stock_id, as_of, lookback_trading_days)
    for d in dates:
        v = main_force_ratio_institutional(db, stock_id, d)
        if v is not None:
            return v, d, "institutional"
    for d in dates:
        v = main_force_ratio_branch(db, stock_id, d)
        if v is not None:
            return v, d, "branch"
    return None, None, None


def main_force_ratio(db: Session, stock_id: str, as_of: date) -> Optional[float]:
    """相容舊邏輯：僅當日法人分母比（舊 API 行為，可能為 None）。"""
    return main_force_ratio_institutional(db, stock_id, as_of)


def custodian_change_rate(db: Session, stock_id: str, as_of: date, weeks: int = 2) -> Optional[float]:
    """集保戶數變化率 %。(本期-上期)/上期*100。"""
    summary = custodian_change_summary(db, stock_id, as_of)
    return summary["change_rate_pct"]


def custodian_change_summary(db: Session, stock_id: str, as_of: date) -> dict[str, Any]:
    """回傳最近兩期集保總戶數與日期，避免 UI 只看到無法解釋的百分比。"""
    rows = db.execute(
        text("""
            SELECT date, people AS total FROM custodian_shareholders
            WHERE stock_id = :sid AND holding_shares_level = '17' AND date <= :ed
            ORDER BY date DESC LIMIT 2
        """),
        {"sid": stock_id, "ed": as_of},
    ).fetchall()
    current_date = str(rows[0][0]) if rows else None
    current_people = int(rows[0][1]) if rows and rows[0][1] is not None else None
    previous_date = str(rows[1][0]) if len(rows) >= 2 else None
    previous_people = int(rows[1][1]) if len(rows) >= 2 and rows[1][1] is not None else None
    change_rate = None
    if current_people is not None and previous_people and previous_people > 0:
        change_rate = (current_people - previous_people) / previous_people * 100.0
    return {
        "current_date": current_date,
        "current_people": current_people,
        "previous_date": previous_date,
        "previous_people": previous_people,
        "change_people": (
            current_people - previous_people
            if current_people is not None and previous_people is not None
            else None
        ),
        "change_rate_pct": change_rate,
        "snapshot_count": len(rows),
    }


def profit_ratio(db: Session, stock_id: str, as_of: date, lookback: int = 20) -> Optional[float]:
    """獲利比率：(當前價 - 主力成本) / 主力成本 * 100%。主力成本用近 lookback 日成交量加權均價近似。"""
    rows = db.execute(
        text("""
            SELECT date, open, high, low, close, volume FROM kline_technical
            WHERE stock_id = :sid AND date <= :ed
              AND high IS NOT NULL AND low IS NOT NULL AND close IS NOT NULL
            ORDER BY date DESC LIMIT :n
        """),
        {"sid": stock_id, "ed": as_of, "n": lookback},
    ).fetchall()
    if not rows:
        return None
    vwap = 0
    total_v = 0
    for r in rows:
        typical = (r[2] + r[3] + r[4]) / 3 if (r[2] and r[3] and r[4]) else r[4]
        vol = int(r[5] or 0)
        vwap += typical * vol
        total_v += vol
    if total_v <= 0:
        return None
    cost = vwap / total_v
    close_row = db.execute(
        text("SELECT close FROM kline_technical WHERE stock_id = :sid AND date = :d"),
        {"sid": stock_id, "d": as_of},
    ).fetchone()
    if not close_row or not close_row[0]:
        return None
    return (close_row[0] - cost) / cost * 100


def chip_strength_summary(db: Session, stock_id: str, as_of: date) -> dict:
    """籌碼強弱摘要。主力比會自動回補至最近一筆法人或分點資料日。"""
    m_pct, m_date, m_src = resolve_main_force_ratio(db, stock_id, as_of)
    custodian = custodian_change_summary(db, stock_id, as_of)
    return {
        "stock_id": stock_id,
        "as_of": str(as_of),
        "main_force_ratio_pct": m_pct,
        "main_force_ratio_date": str(m_date) if m_date else None,
        "main_force_ratio_source": m_src,
        "custodian_change_rate_pct": custodian["change_rate_pct"],
        "custodian": custodian,
        "profit_ratio_pct": profit_ratio(db, stock_id, as_of),
    }


def chip_strength_series(
    db: Session, stock_id: str, end_date: date, days: int = 20
) -> dict[str, Any]:
    """近 N 個交易日的籌碼指標走勢（用於圖表）。當日無法人則以分點淨額佔比。"""
    kdesc = _kline_dates_desc(db, stock_id, end_date, max(5, min(days, 120)))
    kdesc = kdesc[:days]
    kdates = list(reversed(kdesc))
    items: list[dict] = []
    for d in kdates:
        inst = main_force_ratio_institutional(db, stock_id, d)
        if inst is not None:
            m_pct, m_src = inst, "institutional"
        else:
            br = main_force_ratio_branch(db, stock_id, d)
            m_pct, m_src = (br, "branch") if br is not None else (None, None)
        items.append(
            {
                "date": str(d),
                "main_force_ratio_pct": m_pct,
                "main_force_source": m_src,
                "profit_ratio_pct": profit_ratio(db, stock_id, d),
                "custodian_change_rate_pct": custodian_change_rate(db, stock_id, d),
            }
        )
    return {
        "stock_id": stock_id,
        "end_date": str(end_date),
        "count": len(items),
        "items": items,
    }
