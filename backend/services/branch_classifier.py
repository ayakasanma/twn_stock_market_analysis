# backend/services/branch_classifier.py - 分點性質辨識與探索
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, List, Optional
from zoneinfo import ZoneInfo

import pandas as pd
from sqlalchemy import bindparam, text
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

_TAIPEI_TZ = ZoneInfo("Asia/Taipei")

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


def _taipei_today() -> date:
    return datetime.now(_TAIPEI_TZ).date()


def _to_date(value: date | datetime | str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _safe_date_minus(d: date, days: int) -> date:
    try:
        return d - timedelta(days=days)
    except OverflowError:
        return date.min


def _load_stock_name_map(db: Session) -> dict[str, str]:
    rows = db.execute(text("SELECT stock_id, name FROM stock_basic")).fetchall()
    return {str(r[0]): str(r[1] or "") for r in rows if r and r[0]}


def load_branch_nature_cache(db: Session) -> dict[str, str]:
    """一次讀取 branch_point_nature 快取，供批次/唯讀分析重用。"""
    try:
        rows = db.execute(
            text(
                """
                SELECT securities_trader_id, nature
                FROM branch_point_nature
                WHERE nature IS NOT NULL
                """
            )
        ).fetchall()
    except Exception:
        return {}
    return {str(r[0]): str(r[1]) for r in rows if r and r[0] and r[1]}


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
    *,
    persist: bool = True,
    nature_cache: dict[str, str | None] | None = None,
    trader_name: str | None = None,
    as_of: date | None = None,
) -> Optional[str]:
    """
    依歷史進出紀錄推測分點性質。
    簡化規則：高周轉、當買次日賣相關性高 -> 隔日沖；持續淨買、持有久 -> 囤貨/波段；小額分散 -> 散戶。
    """
    tid = str(securities_trader_id)
    if nature_cache is not None and tid in nature_cache:
        return nature_cache[tid]

    if trader_name is not None and any(marker in trader_name for marker in _FOREIGN_CHANNEL_MARKERS):
        if nature_cache is not None:
            nature_cache[tid] = NATURE_FOREIGN
        return NATURE_FOREIGN

    cached_val: str | None = None
    try:
        cached = db.execute(
            text(
                """
                SELECT nature FROM branch_point_nature
                WHERE securities_trader_id = :tid AND nature IS NOT NULL
                """
            ),
            {"tid": tid},
        ).fetchone()
        if cached and cached[0]:
            cached_val = str(cached[0])
    except Exception:
        cached_val = None

    if cached_val == NATURE_FOREIGN:
        if nature_cache is not None:
            nature_cache[tid] = NATURE_FOREIGN
        return NATURE_FOREIGN

    latest_name = trader_name
    if latest_name is None:
        name_row = db.execute(
            text(
                """
                SELECT securities_trader FROM daily_chip
                WHERE securities_trader_id=:tid AND securities_trader IS NOT NULL
                ORDER BY date DESC LIMIT 1
                """
            ),
            {"tid": tid},
        ).fetchone()
        latest_name = str(name_row[0] or "") if name_row else ""

    if any(marker in latest_name for marker in _FOREIGN_CHANNEL_MARKERS):
        if persist and cached_val != NATURE_FOREIGN:
            try:
                _persist_branch_nature(db, tid, NATURE_FOREIGN)
            except Exception:
                db.rollback()
        if nature_cache is not None:
            nature_cache[tid] = NATURE_FOREIGN
        return NATURE_FOREIGN

    if cached_val:
        if nature_cache is not None:
            nature_cache[tid] = cached_val
        return cached_val

    ref_date = _to_date(as_of) if as_of is not None else _taipei_today()
    start = _safe_date_minus(ref_date, lookback_days)
    rows = db.execute(
        text("""
            SELECT date, stock_id, buy, sell FROM daily_chip
            WHERE securities_trader_id = :tid AND date >= :sd AND date <= :ed
            ORDER BY date
        """),
        {"tid": tid, "sd": start.isoformat(), "ed": ref_date.isoformat()},
    ).fetchall()
    if len(rows) < 10:
        if nature_cache is not None:
            nature_cache[tid] = None
        return None
    df = pd.DataFrame(rows, columns=["date", "stock_id", "buy", "sell"])
    df["date"] = pd.to_datetime(df["date"])
    df["net"] = df["buy"] - df["sell"]
    df["volume"] = df["buy"] + df["sell"]
    avg_vol = df["volume"].mean()
    result: str
    if avg_vol < 50:
        result = NATURE_RETAIL
    else:
        by_stock = df.groupby("stock_id")
        next_day_sell_count = 0
        buy_then_sell_count = 0
        for _sid, g in by_stock:
            g = g.sort_values("date")
            if len(g) < 2:
                continue
            dates_idx = g["date"].tolist()
            nets = g["net"].tolist()
            for i in range(len(nets) - 1):
                # 僅相鄰交易日（含連假最多 4 日曆日）視為隔日沖，避免把週一買週五賣算作隔日沖。
                if (dates_idx[i + 1] - dates_idx[i]).days > 4:
                    continue
                net0 = nets[i]
                net1 = nets[i + 1]
                if net0 > 0 and net1 < 0:
                    next_day_sell_count += 1
                if net0 > 0:
                    buy_then_sell_count += 1
        if buy_then_sell_count > 0 and next_day_sell_count / buy_then_sell_count > 0.5:
            result = NATURE_NEXT_DAY
        else:
            total_net = df["net"].sum()
            total_vol = df["volume"].sum()
            if total_vol > 0 and total_net / total_vol > 0.3 and df["date"].nunique() > 20:
                result = NATURE_ACCUMULATE
            elif total_net > 0 and df["date"].nunique() >= 5:
                result = NATURE_SWING
            else:
                result = NATURE_RETAIL

    if persist:
        try:
            _persist_branch_nature(db, tid, result)
        except Exception:
            db.rollback()
    if nature_cache is not None:
        nature_cache[tid] = result
    return result


def get_branch_recent_trades(
    db: Session,
    securities_trader_id: str,
    as_of: date,
    days: int = 5,
) -> List[dict]:
    """分點探索：該分點近期操作標的。"""
    as_of_d = _to_date(as_of)
    start = _safe_date_minus(as_of_d, max(20, int(days) * 3 + 12))
    rows = db.execute(
        text("""
            SELECT date, stock_id, buy, sell, price, securities_trader
            FROM daily_chip
            WHERE securities_trader_id = :tid AND date <= :ed AND date > :sd
            ORDER BY date DESC
        """),
        {"tid": securities_trader_id, "ed": as_of_d.isoformat(), "sd": start.isoformat()},
    ).fetchall()
    if not rows:
        return []
    df = pd.DataFrame(rows, columns=["date", "stock_id", "buy", "sell", "price", "securities_trader"])
    recent_dates = sorted(df["date"].dropna().unique())[-max(1, int(days)):]
    df = df[df["date"].isin(recent_dates)]
    if df.empty:
        return []
    df["net"] = df["buy"] - df["sell"]
    by_stock = df.groupby("stock_id").agg({
        "net": "sum",
        "buy": "sum",
        "sell": "sum",
        "date": "nunique",
    }).rename(columns={"date": "days"})
    by_stock = by_stock.sort_values("net", ascending=False)
    name_map = _load_stock_name_map(db)
    result = []
    for stock_id, row in by_stock.iterrows():
        sid = str(stock_id)
        result.append({
            "stock_id": sid,
            "name": name_map.get(sid, ""),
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
    as_of_d = _to_date(as_of)
    rows = db.execute(
        text("""
            SELECT securities_trader_id, MAX(securities_trader) AS securities_trader,
                   SUM(buy + sell) AS vol
            FROM daily_chip
            WHERE date = :d
            GROUP BY securities_trader_id
            HAVING vol >= :minv
            ORDER BY vol DESC
            LIMIT :lim
        """),
        {"d": as_of_d.isoformat(), "minv": min_volume, "lim": limit},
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
    回傳欄位包含 net_buy（張）、top_trader_name（以「外資/投信/自營」標示，供前端沿用欄位）。
    """
    as_of_d = _to_date(as_of)
    start_k = _safe_date_minus(as_of_d, max(30, lookback * 4 + 14))
    kline_rows = db.execute(
        text(
            """
            SELECT date, stock_id, open, high, low, close, volume
            FROM kline_technical
            WHERE date <= :ed AND date > :sd
              AND open IS NOT NULL AND high IS NOT NULL AND low IS NOT NULL AND close IS NOT NULL
              AND open > 0 AND high > 0 AND low > 0 AND close > 0
              AND volume IS NOT NULL AND volume > 0
            ORDER BY stock_id, date
            """
        ),
        {"ed": as_of_d.isoformat(), "sd": start_k.isoformat()},
    ).fetchall()
    if not kline_rows:
        return []
    kdf = pd.DataFrame(
        kline_rows, columns=["date", "stock_id", "open", "high", "low", "close", "volume"]
    )
    kdf["stock_id"] = kdf["stock_id"].astype(str)
    kdf["date"] = pd.to_datetime(kdf["date"])
    for c in ("open", "high", "low", "close", "volume"):
        kdf[c] = pd.to_numeric(kdf[c], errors="coerce")

    # institutional_daily is stored in shares; convert to board lots (/ 1000.0).
    inst_rows = db.execute(
        text(
            """
            SELECT date, stock_id, (SUM(COALESCE(buy, 0)) - SUM(COALESCE(sell, 0))) / 1000.0 AS net_lots
            FROM institutional_daily
            WHERE date <= :ed AND date > :sd
            GROUP BY date, stock_id
            ORDER BY stock_id, date
            """
        ),
        {"ed": as_of_d.isoformat(), "sd": start_k.isoformat()},
    ).fetchall()
    inst_by_stock: dict[str, pd.DataFrame] = {}
    if inst_rows:
        inst_df = pd.DataFrame(inst_rows, columns=["date", "stock_id", "net"])
        inst_df["stock_id"] = inst_df["stock_id"].astype(str)
        inst_df["date"] = pd.to_datetime(inst_df["date"])
        inst_df["net"] = pd.to_numeric(inst_df["net"], errors="coerce").fillna(0.0)
        inst_by_stock = {str(sid): grp for sid, grp in inst_df.groupby("stock_id", sort=False)}

    name_map = _load_stock_name_map(db)
    result: List[dict] = []
    as_of_ts = pd.Timestamp(as_of_d)

    for stock_id, g in kdf.groupby("stock_id", sort=False):
        sid = str(stock_id)
        g = g.sort_values("date")
        today = g[g["date"] == as_of_ts]
        if today.empty:
            continue
        today = today.iloc[0]
        prev = g[g["date"] < as_of_ts].tail(lookback)
        if len(prev) < max(3, lookback - 1):
            continue
        prev_close = float(prev.iloc[-1]["close"])
        if not prev_close or prev_close <= 0:
            continue
        close = float(today["close"])
        rise_pct = (close - prev_close) / prev_close * 100.0
        avg_vol = float(prev["volume"].mean())
        if not avg_vol or avg_vol <= 0:
            continue
        vol_ratio = float(today["volume"]) / avg_vol
        high, low = float(today["high"]), float(today["low"])
        rng = max(high - low, 1e-9)
        close_ratio = (close - low) / rng

        # 條件 D: 法人異常（已統一為張數）
        inst_cond = False
        inst_1d: float | None = None
        g_inst = inst_by_stock.get(sid)
        if g_inst is not None and not g_inst.empty:
            today_inst = g_inst[g_inst["date"] == as_of_ts]
            prev_inst = g_inst[g_inst["date"] < as_of_ts].tail(lookback)
            if not today_inst.empty:
                inst_1d = float(today_inst.iloc[0]["net"])
                avg_inst = float(prev_inst["net"].mean()) if len(prev_inst) else 0.0
                inst_cond = (inst_1d >= min_net_buy) and (inst_1d >= max(avg_inst * 2.0, float(min_net_buy)))

        cond_a = rise_pct >= min_rise_pct
        cond_b = vol_ratio >= min_volume_ratio
        cond_c = close_ratio >= min_close_ratio
        cond_d = inst_cond
        score = sum([cond_a, cond_b, cond_c, cond_d])
        if not (cond_a and cond_b and (cond_c or cond_d)):
            continue
        if score < 3:
            continue
        source = "法人過熱" if cond_d else "量價追價"
        result.append(
            {
                "stock_id": sid,
                "name": name_map.get(sid, ""),
                "rise_pct": round(rise_pct, 2),
                "volume_ratio": round(vol_ratio, 2),
                "close_ratio": round(close_ratio, 2),
                "net_buy": int(round(inst_1d)) if inst_1d is not None else None,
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
      A. 近 lookback 個交易日法人累積淨買 >= min_net 張（institutional_daily 股數÷1000）
      B. 收盤價 > 20 日均線（趨勢向上）
      C. 近 lookback 日量能穩定：stdev/mean < 0.6（非單日暴衝）
      D. 若有集保週變化資料，週變化 <= 0（籌碼集中）為加分
    按累積淨買降冪，回傳 top `limit`。
    """
    as_of_d = _to_date(as_of)
    # 預留春節與長假緩衝，再依各股實際最近 lookback 個交易日加總。
    start = _safe_date_minus(as_of_d, max(45, lookback * 3 + 15))
    inst_rows = db.execute(
        text(
            """
            SELECT stock_id, date, (SUM(COALESCE(buy, 0)) - SUM(COALESCE(sell, 0))) / 1000.0 AS net_lots
            FROM institutional_daily
            WHERE date <= :ed AND date > :sd
            GROUP BY stock_id, date
            ORDER BY stock_id, date
            """
        ),
        {"ed": as_of_d.isoformat(), "sd": start.isoformat()},
    ).fetchall()
    if not inst_rows:
        return []
    inst_df = pd.DataFrame(inst_rows, columns=["stock_id", "date", "net_lots"])
    inst_df["stock_id"] = inst_df["stock_id"].astype(str)
    inst_df["net_lots"] = pd.to_numeric(inst_df["net_lots"], errors="coerce").fillna(0.0)

    inst_map: dict[str, float] = {}
    for sid, grp in inst_df.groupby("stock_id", sort=False):
        total_lots = float(grp["net_lots"].tail(lookback).sum())
        if total_lots >= float(min_net):
            inst_map[str(sid)] = total_lots
    if not inst_map:
        return []

    candidate_ids = sorted(inst_map)
    kline_rows: list[Any] = []
    kline_stmt = text(
        """
        SELECT date, stock_id, close, volume
        FROM kline_technical
        WHERE date <= :ed AND date > :sd
          AND stock_id IN :sids
          AND open IS NOT NULL AND high IS NOT NULL AND low IS NOT NULL AND close IS NOT NULL
          AND open > 0 AND high > 0 AND low > 0 AND close > 0
          AND volume IS NOT NULL AND volume > 0
        ORDER BY stock_id, date
        """
    ).bindparams(bindparam("sids", expanding=True))
    for i in range(0, len(candidate_ids), 500):
        chunk = candidate_ids[i : i + 500]
        kline_rows.extend(
            db.execute(
                kline_stmt,
                {"ed": as_of_d.isoformat(), "sd": start.isoformat(), "sids": chunk},
            ).fetchall()
        )
    if not kline_rows:
        return []
    kdf = pd.DataFrame(kline_rows, columns=["date", "stock_id", "close", "volume"])
    kdf["stock_id"] = kdf["stock_id"].astype(str)
    kdf["date"] = pd.to_datetime(kdf["date"])
    kdf["close"] = pd.to_numeric(kdf["close"], errors="coerce")
    kdf["volume"] = pd.to_numeric(kdf["volume"], errors="coerce")

    cust_map: dict[str, int] = {}
    cust_stmt = text(
        """
        WITH ranked AS (
          SELECT stock_id, people,
                 ROW_NUMBER() OVER (PARTITION BY stock_id ORDER BY date DESC) AS rn
          FROM custodian_shareholders
          WHERE stock_id IN :sids AND holding_shares_level = '17' AND date <= :ed
        )
        SELECT stock_id, rn, people FROM ranked WHERE rn <= 2
        """
    ).bindparams(bindparam("sids", expanding=True))
    cust_tmp: dict[str, dict[int, int]] = {}
    for i in range(0, len(candidate_ids), 500):
        chunk = candidate_ids[i : i + 500]
        for r in db.execute(cust_stmt, {"sids": chunk, "ed": as_of_d.isoformat()}).fetchall():
            if r and r[0] is not None and r[2] is not None:
                cust_tmp.setdefault(str(r[0]), {})[int(r[1])] = int(r[2])
    for sid, snap in cust_tmp.items():
        if 1 in snap and 2 in snap:
            cust_map[sid] = snap[1] - snap[2]

    name_map = _load_stock_name_map(db)
    result: List[dict] = []
    for stock_id, g in kdf.groupby("stock_id", sort=False):
        sid = str(stock_id)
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
        net_val = int(round(inst_map.get(sid, 0.0)))
        result.append(
            {
                "stock_id": sid,
                "name": name_map.get(sid, ""),
                "net_10d": net_val,  # 維持前端欄位名；實質為近 lookback 個交易日累計（張）
                "lookback": int(lookback),
                "price_above_ma20_pct": round((last_close / ma20 - 1.0) * 100.0, 2),
                "volume_stability": round(1.0 - vol_cv, 2),
                "custodian_change": cust_map.get(sid),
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
    *,
    stock_ids: list[str] | None = None,
) -> List[dict]:
    """
    關鍵分點（參考常見分點心法的可程式化版本）：
    1) 近 lookback 個交易日有淨買超且累積達門檻
    2) 買盤集中度（Top3 淨買分點 / 全市場淨買）夠高
    3) 連續性（近 lookback 日中淨買日數夠多）
    4) 盡量避開隔日沖分點主導

    回傳依 key_score 由高到低排序。
    """
    as_of_d = _to_date(as_of)
    start = _safe_date_minus(as_of_d, max(25, lookback * 3 + 12))
    scoped_ids = [str(s).strip() for s in (stock_ids or []) if str(s).strip()]
    if scoped_ids:
        stmt = text(
            """
            SELECT date, stock_id, securities_trader_id, securities_trader, buy, sell
            FROM daily_chip
            WHERE stock_id IN :sids AND date <= :ed AND date > :sd
            """
        ).bindparams(bindparam("sids", expanding=True))
        rows: list[Any] = []
        for i in range(0, len(scoped_ids), 500):
            rows.extend(
                db.execute(
                    stmt,
                    {"sids": scoped_ids[i : i + 500], "ed": as_of_d.isoformat(), "sd": start.isoformat()},
                ).fetchall()
            )
    else:
        rows = db.execute(
            text(
                """
                SELECT date, stock_id, securities_trader_id, securities_trader, buy, sell
                FROM daily_chip
                WHERE date <= :ed AND date > :sd
                """
            ),
            {"ed": as_of_d.isoformat(), "sd": start.isoformat()},
        ).fetchall()
    if not rows:
        return []
    df = pd.DataFrame(
        rows, columns=["date", "stock_id", "tid", "trader", "buy", "sell"]
    )
    df["stock_id"] = df["stock_id"].astype(str)
    df["date"] = pd.to_datetime(df["date"])
    df["net"] = pd.to_numeric(df["buy"], errors="coerce").fillna(0.0) - pd.to_numeric(df["sell"], errors="coerce").fillna(0.0)
    as_of_ts = pd.Timestamp(as_of_d)

    name_map = _load_stock_name_map(db)
    nature_cache: dict[str, str | None] = dict(load_branch_nature_cache(db))

    result: List[dict] = []
    for stock_id, g in df.groupby("stock_id", sort=False):
        sid = str(stock_id)
        g_valid = g[g["date"] <= as_of_ts]
        if g_valid.empty:
            continue
        recent_dates = sorted(g_valid["date"].dropna().unique())[-max(1, int(lookback)):]
        recent = g_valid[g_valid["date"].isin(recent_dates)]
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
        below_concentration = concentration < min_concentration

        (top_tid, top_name), top_net = by_branch.index[0], float(by_branch.iloc[0])
        top_nature = classify_branch_from_history(
            db,
            str(top_tid),
            lookback_days=60,
            persist=False,
            nature_cache=nature_cache,
            trader_name=str(top_name or ""),
            as_of=as_of_d,
        )
        is_next_day = top_nature == NATURE_NEXT_DAY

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

        reason = (
            f"連續買超日 {buy_days}/{active_days}、"
            f"Top3 集中度 {concentration*100:.1f}% 、"
            f"累積淨買 {int(total_net)} 張"
            + ("，Top1 為隔日沖分點（已扣分）" if is_next_day else "")
        )
        result.append(
            {
                "stock_id": sid,
                "name": name_map.get(sid, ""),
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
