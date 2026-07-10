# backend/services/branch_classifier.py - 分點性質辨識與探索
from datetime import date, datetime, timedelta
from typing import List, Optional
import pandas as pd
from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.models import DailyChip, BranchPointNature

NATURE_NEXT_DAY = "next_day"      # 隔日沖
NATURE_RETAIL = "retail"          # 散戶
NATURE_COMPANY = "company"        # 公司派
NATURE_ACCUMULATE = "accumulate"  # 囤貨主力
NATURE_SWING = "swing"            # 波段主力
NATURE_FOREIGN = "foreign"
NATURE_TRUST = "trust"
NATURE_DEALER = "dealer"

_FOREIGN_CHANNEL_MARKERS = (
    "摩根大通",
    "摩根士丹利",
    "美林",
    "瑞銀",
    "花旗",
    "麥格理",
    "野村",
    "高盛",
    "法銀巴黎",
    "法國興業",
    "匯豐",
    "瑞士信貸",
    "巴克萊",
    "德意志",
)


def _persist_branch_nature(db: Session, securities_trader_id: str, nature: str) -> None:
    db.execute(
        text(
            """
            INSERT INTO branch_point_nature(securities_trader_id, nature)
            VALUES(:tid, :n)
            ON CONFLICT(securities_trader_id) DO UPDATE SET
              nature=excluded.nature
            """
        ),
        {"tid": securities_trader_id, "n": nature},
    )
    db.commit()


def classify_branch_from_history(
    db: Session,
    securities_trader_id: str,
    lookback_days: int = 60,
) -> Optional[str]:
    """
    依歷史進出紀錄推測分點性質。
    簡化規則：高周轉、當買次日賣相關性高 -> 隔日沖；持續淨買、持有久 -> 囤貨/波段；小額分散 -> 散戶。
    """
    name_row = db.execute(
        text(
            """
            SELECT securities_trader FROM daily_chip
            WHERE securities_trader_id=:tid AND securities_trader IS NOT NULL
            ORDER BY date DESC LIMIT 1
            """
        ),
        {"tid": securities_trader_id},
    ).fetchone()
    latest_name = str(name_row[0] or "") if name_row else ""
    if any(marker in latest_name for marker in _FOREIGN_CHANNEL_MARKERS):
        _persist_branch_nature(db, securities_trader_id, NATURE_FOREIGN)
        return NATURE_FOREIGN

    cached = db.execute(
        text(
            """
            SELECT nature FROM branch_point_nature
            WHERE securities_trader_id = :tid AND nature IS NOT NULL
            """
        ),
        {"tid": securities_trader_id},
    ).fetchone()
    if cached and cached[0]:
        return str(cached[0])

    start = date.today() - timedelta(days=lookback_days)
    rows = db.execute(
        text("""
            SELECT date, stock_id, buy, sell FROM daily_chip
            WHERE securities_trader_id = :tid AND date >= :sd
            ORDER BY date
        """),
        {"tid": securities_trader_id, "sd": start},
    ).fetchall()
    if len(rows) < 10:
        return None
    df = pd.DataFrame(rows, columns=["date", "stock_id", "buy", "sell"])
    df["date"] = pd.to_datetime(df["date"])
    df["net"] = df["buy"] - df["sell"]
    df["volume"] = df["buy"] + df["sell"]
    avg_vol = df["volume"].mean()
    if avg_vol < 50:
        result = NATURE_RETAIL
        _persist_branch_nature(db, securities_trader_id, result)
        return result
    by_stock = df.groupby("stock_id")
    next_day_sell_count = 0
    buy_then_sell_count = 0
    for sid, g in by_stock:
        g = g.sort_values("date")
        if len(g) < 2:
            continue
        g = g.set_index("date")
        for i in range(len(g) - 1):
            d0 = g.index[i]
            d1 = g.index[i + 1]
            if (d1 - d0).days > 7:
                continue
            net0 = g.iloc[i]["net"]
            net1 = g.iloc[i + 1]["net"]
            if net0 > 0 and net1 < 0:
                next_day_sell_count += 1
            if net0 > 0:
                buy_then_sell_count += 1
    if buy_then_sell_count > 0 and next_day_sell_count / buy_then_sell_count > 0.5:
        result = NATURE_NEXT_DAY
        _persist_branch_nature(db, securities_trader_id, result)
        return result
    total_net = df["net"].sum()
    total_vol = df["volume"].sum()
    if total_vol > 0 and total_net / total_vol > 0.3 and df["date"].nunique() > 20:
        result = NATURE_ACCUMULATE
        _persist_branch_nature(db, securities_trader_id, result)
        return result
    if total_net > 0 and df["date"].nunique() >= 5:
        result = NATURE_SWING
        _persist_branch_nature(db, securities_trader_id, result)
        return result
    result = NATURE_RETAIL
    _persist_branch_nature(db, securities_trader_id, result)
    return result


def get_branch_recent_trades(
    db: Session,
    securities_trader_id: str,
    as_of: date,
    days: int = 5,
) -> List[dict]:
    """分點探索：該分點近期操作標的。"""
    start = as_of - timedelta(days=days * 2)
    rows = db.execute(
        text("""
            SELECT date, stock_id, buy, sell, price, securities_trader
            FROM daily_chip
            WHERE securities_trader_id = :tid AND date <= :ed AND date > :sd
            ORDER BY date DESC
        """),
        {"tid": securities_trader_id, "ed": as_of, "sd": start},
    ).fetchall()
    if not rows:
        return []
    df = pd.DataFrame(rows, columns=["date", "stock_id", "buy", "sell", "price", "securities_trader"])
    df["net"] = df["buy"] - df["sell"]
    by_stock = df.groupby("stock_id").agg({
        "net": "sum",
        "buy": "sum",
        "sell": "sum",
        "date": "count",
    }).rename(columns={"date": "days"})
    by_stock = by_stock.sort_values("net", ascending=False)
    result = []
    for stock_id, row in by_stock.iterrows():
        name_row = db.execute(text("SELECT name FROM stock_basic WHERE stock_id = :sid"), {"sid": stock_id}).fetchone()
        result.append({
            "stock_id": stock_id,
            "name": name_row[0] if name_row else "",
            "net": int(row["net"]),
            "buy": int(row["buy"]),
            "sell": int(row["sell"]),
            "days": int(row["days"]),
        })
    return result


def list_branches_with_volume(
    db: Session,
    as_of: date,
    min_volume: int = 1000,
    limit: int = 100,
) -> List[dict]:
    """有交易量的分點列表（供分點探索選單）。"""
    rows = db.execute(
        text("""
            SELECT securities_trader_id, securities_trader, SUM(buy + sell) AS vol
            FROM daily_chip
            WHERE date = :d
            GROUP BY securities_trader_id, securities_trader
            HAVING vol >= :minv
            ORDER BY vol DESC
            LIMIT :lim
        """),
        {"d": as_of, "minv": min_volume, "lim": limit},
    ).fetchall()
    return [
        {"securities_trader_id": r[0], "securities_trader": r[1], "volume": int(r[2])}
        for r in rows
    ]


def next_day_pressure_stocks(
    db: Session,
    as_of: date,
    min_net_buy: int = 500,
    min_rise_pct: float = 4.0,
    min_volume_ratio: float = 1.8,
    min_close_ratio: float = 0.7,
    lookback: int = 5,
    limit: int = 50,
) -> List[dict]:
    """
    隔日賣壓股（量價+法人版，不依賴分點資料）。

    判斷訊號（分點資料缺席時之代理）：
      A. 當日漲幅 >= min_rise_pct%                → 短線衝高
      B. 當日量能 >= 近 lookback 日均量 * min_volume_ratio → 爆量
      C. 收盤位置 (close-low)/(high-low) >= min_close_ratio → 收高表示追價
      D. 當日法人淨買 >= min_net_buy（張）且 >= 近 lookback 日均法人淨買 * 2
         → 法人短線過熱，隔日易獲利了結
    規則：至少命中 A+B 以上並且 C 或 D 其一，且分數 >= 3/4。
    回傳欄位包含 net_buy、top_trader_name（以「外資/投信/自營」標示，供前端沿用欄位）。
    """
    # 取 (as_of - 30 days, as_of] 區間所有股票的 K 線
    start_k = as_of - timedelta(days=lookback * 4 + 10)
    kline_rows = db.execute(
        text(
            """
            SELECT date, stock_id, open, high, low, close, volume
            FROM kline_technical
            WHERE date <= :ed AND date > :sd
            """
        ),
        {"ed": as_of, "sd": start_k},
    ).fetchall()
    if not kline_rows:
        return []
    kdf = pd.DataFrame(
        kline_rows, columns=["date", "stock_id", "open", "high", "low", "close", "volume"]
    )
    kdf["date"] = pd.to_datetime(kdf["date"])
    # 取 (as_of - 30 days, as_of] 區間法人淨買
    inst_rows = db.execute(
        text(
            """
            SELECT date, stock_id, SUM(buy) - SUM(sell) AS net
            FROM institutional_daily
            WHERE date <= :ed AND date > :sd
            GROUP BY date, stock_id
            """
        ),
        {"ed": as_of, "sd": start_k},
    ).fetchall()
    inst_df = pd.DataFrame(inst_rows, columns=["date", "stock_id", "net"])
    if not inst_df.empty:
        inst_df["date"] = pd.to_datetime(inst_df["date"])

    result: List[dict] = []
    as_of_ts = pd.Timestamp(as_of)

    for stock_id, g in kdf.groupby("stock_id"):
        g = g.sort_values("date")
        today = g[g["date"] == as_of_ts]
        if today.empty:
            continue
        today = today.iloc[0]
        prev = g[g["date"] < as_of_ts].tail(lookback)
        if len(prev) < max(3, lookback - 1):
            continue
        # 前一日收盤
        prev_close = prev.iloc[-1]["close"]
        if not prev_close or prev_close <= 0:
            continue
        rise_pct = (today["close"] - prev_close) / prev_close * 100
        avg_vol = prev["volume"].mean()
        if not avg_vol or avg_vol <= 0:
            continue
        vol_ratio = float(today["volume"] / avg_vol)
        high, low, close = float(today["high"]), float(today["low"]), float(today["close"])
        rng = max(high - low, 1e-9)
        close_ratio = (close - low) / rng

        # 條件 D: 法人異常
        inst_cond = False
        inst_1d = None
        if not inst_df.empty:
            g_inst = inst_df[inst_df["stock_id"] == stock_id]
            today_inst = g_inst[g_inst["date"] == as_of_ts]
            prev_inst = g_inst[g_inst["date"] < as_of_ts].tail(lookback)
            if not today_inst.empty:
                inst_1d = float(today_inst.iloc[0]["net"])
                avg_inst = float(prev_inst["net"].mean()) if len(prev_inst) else 0.0
                inst_cond = (inst_1d >= min_net_buy) and (inst_1d >= max(avg_inst * 2, min_net_buy))

        cond_a = rise_pct >= min_rise_pct
        cond_b = vol_ratio >= min_volume_ratio
        cond_c = close_ratio >= min_close_ratio
        cond_d = inst_cond
        score = sum([cond_a, cond_b, cond_c, cond_d])
        # 必要條件：A+B 成立，且 C/D 至少 1 個
        if not (cond_a and cond_b and (cond_c or cond_d)):
            continue
        if score < 3:
            continue
        name_row = db.execute(
            text("SELECT name FROM stock_basic WHERE stock_id = :sid"), {"sid": stock_id}
        ).fetchone()
        # 沿用前端「主要分點」欄位，以訊號來源標示
        source = "法人過熱" if cond_d else "量價追價"
        result.append(
            {
                "stock_id": stock_id,
                "name": name_row[0] if name_row else "",
                "rise_pct": round(rise_pct, 2),
                "volume_ratio": round(vol_ratio, 2),
                "close_ratio": round(close_ratio, 2),
                "net_buy": int(inst_1d) if inst_1d is not None else None,
                "top_trader_id": "",
                "top_trader_name": source,
                "score": int(score),
            }
        )

    result.sort(key=lambda r: (r["score"], r["rise_pct"] or 0.0, r["volume_ratio"] or 0.0), reverse=True)
    return result[:limit]


def swing_main_stocks(
    db: Session,
    as_of: date,
    lookback: int = 20,
    min_net: int = 2000,
    limit: int = 50,
) -> List[dict]:
    """
    波段主力佈局（法人+趨勢版）。

    篩選訊號：
      A. 近 lookback 日法人累積淨買 >= min_net 張
      B. 收盤價 > 20 日均線（趨勢向上）
      C. 近 lookback 日量能穩定：stdev/mean < 0.6（非單日暴衝）
      D. 若有集保週變化資料，週變化 <= 0（籌碼集中）為加分
    按累積淨買降冪，回傳 top `limit`。
    """
    start = as_of - timedelta(days=lookback * 3)
    # 法人累積淨買
    inst_rows = db.execute(
        text(
            """
            SELECT stock_id, SUM(buy) - SUM(sell) AS net
            FROM institutional_daily
            WHERE date <= :ed AND date > :sd
            GROUP BY stock_id
            HAVING net >= :minn
            """
        ),
        {"ed": as_of, "sd": start, "minn": min_net},
    ).fetchall()
    if not inst_rows:
        return []
    inst_df = pd.DataFrame(inst_rows, columns=["stock_id", "net"])

    # 一次把 K 線拉出來算 MA20 與量能穩定度
    kline_rows = db.execute(
        text(
            """
            SELECT date, stock_id, close, volume
            FROM kline_technical
            WHERE date <= :ed AND date > :sd AND stock_id IN ({sids})
            """.format(
                sids=",".join(f"'{s}'" for s in inst_df["stock_id"].tolist())
            )
        ),
        {"ed": as_of, "sd": start},
    ).fetchall() if len(inst_df) else []
    kdf = pd.DataFrame(kline_rows, columns=["date", "stock_id", "close", "volume"])
    if kdf.empty:
        return []
    kdf["date"] = pd.to_datetime(kdf["date"])

    inst_map = dict(zip(inst_df["stock_id"], inst_df["net"].astype(float)))
    result: List[dict] = []
    for stock_id, g in kdf.groupby("stock_id"):
        g = g.sort_values("date").tail(lookback + 5)
        if len(g) < max(10, lookback // 2):
            continue
        last_close = float(g["close"].iloc[-1])
        ma20 = float(g["close"].tail(lookback).mean())
        if not ma20 or last_close <= ma20:
            continue
        vol_mean = float(g["volume"].tail(lookback).mean())
        vol_std = float(g["volume"].tail(lookback).std(ddof=0))
        if not vol_mean or vol_mean <= 0:
            continue
        vol_cv = vol_std / vol_mean
        if vol_cv >= 0.6:
            continue
        net_val = int(inst_map.get(stock_id, 0))
        # 集保戶數週變化（若可得）
        cust_row = db.execute(
            text(
                """
                SELECT date, people FROM custodian_shareholders
                WHERE stock_id = :sid AND holding_shares_level = '17' AND date <= :ed
                ORDER BY date DESC LIMIT 2
                """
            ),
            {"sid": stock_id, "ed": as_of},
        ).fetchall()
        cust_change = None
        if len(cust_row) >= 2:
            cust_change = int(cust_row[0][1]) - int(cust_row[1][1])
        name_row = db.execute(
            text("SELECT name FROM stock_basic WHERE stock_id = :sid"), {"sid": stock_id}
        ).fetchone()
        result.append(
            {
                "stock_id": stock_id,
                "name": name_row[0] if name_row else "",
                "net_10d": net_val,  # 維持前端欄位名；實質為近 lookback 日累計
                "lookback": int(lookback),
                "price_above_ma20_pct": round((last_close / ma20 - 1) * 100, 2),
                "volume_stability": round(1 - vol_cv, 2),  # 越高越穩定
                "custodian_change": cust_change,
            }
        )

    result.sort(key=lambda r: (r["net_10d"], r["volume_stability"]), reverse=True)
    return result[:limit]


def key_branch_stocks(
    db: Session,
    as_of: date,
    lookback: int = 10,
    min_total_net: int = 300,
    min_concentration: float = 0.25,
    limit: int = 80,
) -> List[dict]:
    """
    關鍵分點（參考常見分點心法的可程式化版本）：
    1) 近 lookback 日有淨買超且累積達門檻
    2) 買盤集中度（Top3 淨買分點 / 全市場淨買）夠高
    3) 連續性（近 lookback 日中淨買日數夠多）
    4) 盡量避開隔日沖分點主導

    回傳依 key_score 由高到低排序。
    """
    start = as_of - timedelta(days=lookback * 3)
    rows = db.execute(
        text(
            """
            SELECT date, stock_id, securities_trader_id, securities_trader, buy, sell
            FROM daily_chip
            WHERE date <= :ed AND date > :sd
            """
        ),
        {"ed": as_of, "sd": start},
    ).fetchall()
    if not rows:
        return []
    df = pd.DataFrame(
        rows, columns=["date", "stock_id", "tid", "trader", "buy", "sell"]
    )
    df["date"] = pd.to_datetime(df["date"])
    df["net"] = df["buy"] - df["sell"]
    as_of_ts = pd.Timestamp(as_of)

    result: List[dict] = []
    for stock_id, g in df.groupby("stock_id"):
        g = g.sort_values("date")
        # 限定最近 lookback 交易樣本
        recent = g[g["date"] <= as_of_ts].tail(max(lookback * 20, 1000))
        if recent.empty:
            continue

        by_date = recent.groupby("date")["net"].sum().sort_index()
        if by_date.empty:
            continue
        total_net = float(by_date.sum())
        if total_net <= 0:
            continue
        buy_days = int((by_date > 0).sum())
        active_days = int(len(by_date))
        # 允許單日資料也能出結果（例如剛匯入當日 CSV），避免前端長期顯示空白
        if active_days < 1:
            continue

        by_branch = recent.groupby(["tid", "trader"])["net"].sum().sort_values(ascending=False)
        if by_branch.empty:
            continue
        top_buy = by_branch[by_branch > 0].head(3)
        top_buy_net = float(top_buy.sum()) if len(top_buy) else 0.0
        if top_buy_net <= 0:
            continue
        concentration = min(1.0, top_buy_net / max(total_net, 1e-9))
        # 不直接剔除，改為低於門檻時扣分，避免資料稀疏時完全無結果
        below_concentration = concentration < min_concentration

        # Top1 分點 + 性質判定
        (top_tid, top_name), top_net = by_branch.index[0], float(by_branch.iloc[0])
        top_nature = classify_branch_from_history(db, str(top_tid), lookback_days=60)
        is_next_day = top_nature == NATURE_NEXT_DAY

        # 分數：連續買 + 集中度 + 主導分點淨買；隔日沖扣分
        continuity_score = (buy_days / max(active_days, 1)) * 100.0
        net_score = min(100.0, total_net / max(min_total_net, 1) * 18.0)
        concentration_score = concentration * 100.0
        next_day_penalty = 35.0 if is_next_day else 0.0
        threshold_penalty = 0.0
        if total_net < min_total_net:
            threshold_penalty += 20.0
        if below_concentration:
            threshold_penalty += 20.0
        key_score = round(
            continuity_score * 0.35
            + concentration_score * 0.35
            + net_score * 0.30
            - next_day_penalty,
            2,
        )
        key_score = round(key_score - threshold_penalty, 2)
        if key_score <= 0:
            continue

        name_row = db.execute(
            text("SELECT name FROM stock_basic WHERE stock_id = :sid"),
            {"sid": str(stock_id)},
        ).fetchone()
        reason = (
            f"連續買超日 {buy_days}/{active_days}、"
            f"Top3 集中度 {concentration*100:.1f}% 、"
            f"累積淨買 {int(total_net)} 張"
            + ("，Top1 為隔日沖分點（已扣分）" if is_next_day else "")
        )
        result.append(
            {
                "stock_id": str(stock_id),
                "name": name_row[0] if name_row else "",
                "key_score": key_score,
                "reason": reason,
                "buy_days": buy_days,
                "active_days": active_days,
                "total_net": int(total_net),
                "top3_concentration": round(concentration, 4),
                "top_branch_id": str(top_tid),
                "top_branch_name": top_name or "",
                "top_branch_net": int(top_net),
                "top_branch_nature": top_nature,
                "next_day_risk": bool(is_next_day),
                "below_min_total_net": bool(total_net < min_total_net),
                "below_min_concentration": bool(below_concentration),
            }
        )

    result.sort(
        key=lambda r: (
            r.get("key_score", 0),
            r.get("top3_concentration", 0),
            r.get("total_net", 0),
        ),
        reverse=True,
    )
    return result[:limit]
