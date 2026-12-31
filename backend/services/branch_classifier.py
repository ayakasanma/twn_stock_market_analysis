# backend/services/branch_classifier.py - 分點性質辨識與探索
from __future__ import annotations

from datetime import date, datetime, timedelta
import math
from typing import Any, List, Optional
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
from sqlalchemy import bindparam, text
from sqlalchemy.orm import Session

from backend.models import DailyChip, BranchPointNature


def _finite_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, (bool, np.bool_)):
        return None
    try:
        fv = float(value)
    except (TypeError, ValueError):
        return None
    return fv if math.isfinite(fv) else None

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
    use_nature_cache: bool = True,
) -> Optional[str]:
    """
    依歷史進出紀錄推測分點性質。
    簡化規則：高周轉、當買次日賣相關性高 -> 隔日沖；持續淨買、持有久 -> 囤貨/波段；小額分散 -> 散戶。
    When use_nature_cache=False, skips all branch_point_nature reads and writes and classifies strictly
    from daily_chip rows <= as_of (read-only PIT safe).
    """
    tid = str(securities_trader_id)
    ref_date = _to_date(as_of) if as_of is not None else _taipei_today()

    if use_nature_cache and nature_cache is not None and tid in nature_cache:
        return nature_cache[tid]

    if trader_name is not None and any(marker in trader_name for marker in _FOREIGN_CHANNEL_MARKERS):
        if use_nature_cache and nature_cache is not None:
            nature_cache[tid] = NATURE_FOREIGN
        return NATURE_FOREIGN

    cached_val: str | None = None
    if use_nature_cache:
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
        if as_of is not None:
            name_row = db.execute(
                text(
                    """
                    SELECT securities_trader FROM daily_chip
                    WHERE securities_trader_id=:tid
                      AND securities_trader IS NOT NULL
                      AND date <= :ed
                    ORDER BY date DESC LIMIT 1
                    """
                ),
                {"tid": tid, "ed": ref_date.isoformat()},
            ).fetchone()
        else:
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
        if persist and use_nature_cache and cached_val != NATURE_FOREIGN:
            try:
                _persist_branch_nature(db, tid, NATURE_FOREIGN)
            except Exception:
                db.rollback()
        if use_nature_cache and nature_cache is not None:
            nature_cache[tid] = NATURE_FOREIGN
        return NATURE_FOREIGN

    if use_nature_cache and cached_val:
        if nature_cache is not None:
            nature_cache[tid] = cached_val
        return cached_val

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
        if use_nature_cache and nature_cache is not None:
            nature_cache[tid] = None
        return None

    date_memo: dict[Any, Any] = {}

    def _parse_ts(raw_d: Any) -> Any:
        cached_d = date_memo.get(raw_d)
        if cached_d is not None or raw_d in date_memo:
            return cached_d
        parsed: Any = None
        if isinstance(raw_d, datetime):
            parsed = raw_d
        elif isinstance(raw_d, date):
            parsed = datetime(raw_d.year, raw_d.month, raw_d.day)
        elif isinstance(raw_d, str) and len(raw_d) == 10 and raw_d[4] == "-" and raw_d[7] == "-":
            try:
                d_iso = date.fromisoformat(raw_d)
                parsed = datetime(d_iso.year, d_iso.month, d_iso.day)
            except (TypeError, ValueError, OverflowError):
                parsed = None
        if parsed is None and raw_d is not None:
            ts = pd.to_datetime(raw_d, errors="coerce")
            if not pd.isna(ts):
                parsed = ts.to_pydatetime()
        if parsed is not None and getattr(parsed, "tzinfo", None) is not None:
            parsed = parsed.replace(tzinfo=None)
        date_memo[raw_d] = parsed
        return parsed

    valid_count = 0
    vol_vals: list[float] = []
    net_vals: list[float] = []
    unique_dates: set[Any] = set()
    by_stock: dict[Any, list[tuple[Any, float]]] = {}
    vol_sum = 0.0
    net_sum = 0.0

    for raw_d, raw_sid, raw_b, raw_s in rows:
        dt = _parse_ts(raw_d)
        if dt is None:
            continue
        if type(raw_b) is int or type(raw_b) is float:
            b_f = float(raw_b)
        elif raw_b is None:
            continue
        else:
            try:
                b_f = float(raw_b)
            except (TypeError, ValueError, OverflowError):
                continue
        if not math.isfinite(b_f):
            continue
        if type(raw_s) is int or type(raw_s) is float:
            s_f = float(raw_s)
        elif raw_s is None:
            continue
        else:
            try:
                s_f = float(raw_s)
            except (TypeError, ValueError, OverflowError):
                continue
        if not math.isfinite(s_f):
            continue
        net_f = b_f - s_f
        vol_f = b_f + s_f
        if not (math.isfinite(net_f) and math.isfinite(vol_f)):
            continue
        valid_count += 1
        vol_vals.append(vol_f)
        net_vals.append(net_f)
        vol_sum += vol_f
        net_sum += net_f
        unique_dates.add(dt)
        if raw_sid is not None and not (isinstance(raw_sid, float) and math.isnan(raw_sid)):
            by_stock.setdefault(raw_sid, []).append((dt, net_f))

    if valid_count < 10:
        if use_nature_cache and nature_cache is not None:
            nature_cache[tid] = None
        return None

    avg_vol = vol_sum / float(valid_count)
    if not math.isfinite(avg_vol):
        inv_n = float(valid_count)
        avg_vol = sum(v / inv_n for v in vol_vals)

    result: str
    if not math.isfinite(avg_vol) or avg_vol < 50:
        result = NATURE_RETAIL
    else:
        next_day_sell_count = 0
        buy_then_sell_count = 0
        for entries in by_stock.values():
            n_ent = len(entries)
            if n_ent < 2:
                continue
            # SQL orders by date string; verify monotonic timestamp order and sort only if needed.
            is_sorted = True
            prev_dt = entries[0][0]
            for idx_e in range(1, n_ent):
                cur_dt = entries[idx_e][0]
                if cur_dt < prev_dt:
                    is_sorted = False
                    break
                prev_dt = cur_dt
            if not is_sorted:
                entries.sort(key=lambda item: item[0])
            for idx_e in range(n_ent - 1):
                # 僅接受相鄰交易日（次日或週五→週一），避免把週一買週五賣算作隔日沖。
                d0 = entries[idx_e][0]
                d1 = entries[idx_e + 1][0]
                gap_days = (d1 - d0).days
                is_adj_td = (gap_days == 1) or (d0.weekday() == 4 and d1.weekday() == 0 and gap_days == 3)
                if not is_adj_td:
                    continue
                net0 = entries[idx_e][1]
                if net0 > 0.0:
                    buy_then_sell_count += 1
                    if entries[idx_e + 1][1] < 0.0:
                        next_day_sell_count += 1
        if buy_then_sell_count >= 5 and next_day_sell_count / buy_then_sell_count > 0.5:
            result = NATURE_NEXT_DAY
        else:
            if math.isfinite(net_sum) and math.isfinite(vol_sum) and vol_sum > 0.0:
                ratio: float | None = net_sum / vol_sum
                net_positive = net_sum > 0.0
            else:
                max_net = max((abs(v) for v in net_vals), default=0.0)
                max_vol = max((abs(v) for v in vol_vals), default=0.0)
                scale_c = max(max_net, max_vol)
                if scale_c > 0.0 and math.isfinite(scale_c):
                    net_s = sum(v / scale_c for v in net_vals)
                    vol_s = sum(v / scale_c for v in vol_vals)
                    ratio = (net_s / vol_s) if (math.isfinite(net_s) and math.isfinite(vol_s) and vol_s > 0.0) else None
                    net_positive = math.isfinite(net_s) and net_s > 0.0
                else:
                    ratio = None
                    net_positive = False
            n_unique_dates = len(unique_dates)
            if ratio is not None and math.isfinite(ratio) and ratio > 0.3 and n_unique_dates > 20:
                result = NATURE_ACCUMULATE
            elif n_unique_dates >= 5 and (
                net_positive or (ratio is not None and math.isfinite(ratio) and abs(ratio) >= 0.05)
            ):
                # Large active brokers (avg_vol >= 50) that are net selling over the window
                # are still swing/institutional channels, never retail.
                result = NATURE_SWING
            else:
                result = NATURE_RETAIL

    if persist and use_nature_cache:
        try:
            _persist_branch_nature(db, tid, result)
        except Exception:
            db.rollback()
    if use_nature_cache and nature_cache is not None:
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
    buy_s = pd.to_numeric(df["buy"], errors="coerce")
    sell_s = pd.to_numeric(df["sell"], errors="coerce")
    valid = np.isfinite(buy_s.to_numpy(dtype=np.float64, na_value=np.nan)) & np.isfinite(sell_s.to_numpy(dtype=np.float64, na_value=np.nan))
    df = df.loc[valid].copy()
    if df.empty:
        return []
    df["buy"] = buy_s.loc[df.index].astype(float)
    df["sell"] = sell_s.loc[df.index].astype(float)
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
        net_v = _finite_float(row["net"])
        buy_v = _finite_float(row["buy"])
        sell_v = _finite_float(row["sell"])
        if net_v is None or buy_v is None or sell_v is None:
            continue
        sid = str(stock_id)
        result.append({
            "stock_id": sid,
            "name": name_map.get(sid, ""),
            "net": int(round(net_v)),
            "buy": int(round(buy_v)),
            "sell": int(round(sell_v)),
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
                   SUM(
                       (CASE WHEN typeof(buy) IN ('integer', 'real') AND ABS(buy) < 9e999 THEN buy ELSE 0 END)
                       + (CASE WHEN typeof(sell) IN ('integer', 'real') AND ABS(sell) < 9e999 THEN sell ELSE 0 END)
                   ) AS vol
            FROM daily_chip
            WHERE date = :d
            GROUP BY securities_trader_id
            HAVING vol >= :minv
            ORDER BY vol DESC
            LIMIT :lim
        """),
        {"d": as_of_d.isoformat(), "minv": min_volume, "lim": limit},
    ).fetchall()
    out: List[dict] = []
    for r in rows:
        vol_v = _finite_float(r[2])
        if vol_v is None:
            continue
        out.append({"securities_trader_id": r[0], "securities_trader": r[1], "volume": int(round(vol_v))})
    return out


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
    kdf["date"] = pd.to_datetime(kdf["date"], errors="coerce")
    for c in ("open", "high", "low", "close", "volume"):
        kdf[c] = pd.to_numeric(kdf[c], errors="coerce")
    valid_k = kdf["date"].notna().to_numpy()
    for c in ("open", "high", "low", "close", "volume"):
        arr = kdf[c].to_numpy(dtype=np.float64, na_value=np.nan)
        valid_k = valid_k & np.isfinite(arr) & (arr > 0.0)
    kdf = kdf.loc[valid_k]
    if kdf.empty:
        return []

    # institutional_daily is stored in shares; convert to board lots (/ 1000.0).
    inst_rows = db.execute(
        text(
            """
            SELECT date, stock_id,
                   (
                       SUM(CASE WHEN typeof(buy) IN ('integer', 'real') AND ABS(buy) < 9e999 THEN buy ELSE 0 END)
                       - SUM(CASE WHEN typeof(sell) IN ('integer', 'real') AND ABS(sell) < 9e999 THEN sell ELSE 0 END)
                   ) / 1000.0 AS net_lots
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
        inst_df["date"] = pd.to_datetime(inst_df["date"], errors="coerce")
        inst_df = inst_df.dropna(subset=["date"])
        net_s = pd.to_numeric(inst_df["net"], errors="coerce")
        inst_df["net"] = net_s.where(np.isfinite(net_s), 0.0)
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
        prev_close = _finite_float(prev.iloc[-1]["close"])
        close = _finite_float(today["close"])
        today_vol = _finite_float(today["volume"])
        prev_vol_arr = prev["volume"].to_numpy(dtype=np.float64)
        with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
            raw_avg_vol = float(prev_vol_arr.mean()) if len(prev_vol_arr) else float("nan")
            if not math.isfinite(raw_avg_vol) and len(prev_vol_arr):
                raw_avg_vol = float((prev_vol_arr / float(len(prev_vol_arr))).sum())
        avg_vol = _finite_float(raw_avg_vol)
        high = _finite_float(today["high"])
        low = _finite_float(today["low"])
        if (
            prev_close is None or prev_close <= 0
            or close is None or close <= 0
            or today_vol is None or today_vol <= 0
            or avg_vol is None or avg_vol <= 0
            or high is None or low is None
        ):
            continue
        with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
            rise_pct = (close - prev_close) / prev_close * 100.0
            vol_ratio = today_vol / avg_vol
            rng = max(high - low, 1e-9)
            close_ratio = (close - low) / rng
        if not (math.isfinite(rise_pct) and math.isfinite(vol_ratio) and math.isfinite(close_ratio)):
            continue

        # 條件 D: 法人異常（已統一為張數）
        inst_cond = False
        inst_1d: float | None = None
        g_inst = inst_by_stock.get(sid)
        if g_inst is not None and not g_inst.empty:
            today_inst = g_inst[g_inst["date"] == as_of_ts]
            prev_inst = g_inst[g_inst["date"] < as_of_ts].tail(lookback)
            if not today_inst.empty:
                cand_1d = _finite_float(today_inst.iloc[0]["net"])
                if cand_1d is not None:
                    inst_1d = cand_1d
                    if len(prev_inst):
                        pi_arr = prev_inst["net"].to_numpy(dtype=np.float64)
                        with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
                            raw_avg_inst = float(pi_arr.mean())
                            if not math.isfinite(raw_avg_inst):
                                raw_avg_inst = float((pi_arr / float(len(pi_arr))).sum())
                        avg_inst_raw = _finite_float(raw_avg_inst)
                    else:
                        avg_inst_raw = 0.0
                    avg_inst = avg_inst_raw if avg_inst_raw is not None else 0.0
                    with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
                        inst_thr = max(avg_inst * 2.0, float(min_net_buy))
                    inst_cond = (inst_1d >= min_net_buy) and (inst_1d >= inst_thr)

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
                "net_buy": int(round(inst_1d)) if inst_1d is not None and math.isfinite(inst_1d) else None,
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
    *,
    strict_recency: bool = False,
    strict_pit: bool = False,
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
            SELECT stock_id, date,
                   (
                       SUM(CASE WHEN typeof(buy) IN ('integer', 'real') AND ABS(buy) < 9e999 THEN buy ELSE 0 END)
                       - SUM(CASE WHEN typeof(sell) IN ('integer', 'real') AND ABS(sell) < 9e999 THEN sell ELSE 0 END)
                   ) / 1000.0 AS net_lots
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
    inst_df["date"] = pd.to_datetime(inst_df["date"], errors="coerce")
    inst_df = inst_df.dropna(subset=["date"])
    nl_s = pd.to_numeric(inst_df["net_lots"], errors="coerce")
    inst_df["net_lots"] = nl_s.where(np.isfinite(nl_s), 0.0)
    as_of_ts = pd.Timestamp(as_of_d)

    inst_map: dict[str, float] = {}
    for sid, grp in inst_df.groupby("stock_id", sort=False):
        grp = grp.sort_values("date")
        if strict_recency and (grp.empty or _to_date(grp["date"].iloc[-1]) != as_of_d):
            continue
        with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
            total_lots = float(grp["net_lots"].tail(lookback).sum())
        if math.isfinite(total_lots) and total_lots >= float(min_net):
            inst_map[str(sid)] = total_lots
    if not inst_map:
        return []

    candidate_ids = sorted(inst_map)
    kline_start = _safe_date_minus(as_of_d, max(60, max(lookback, 20) * 3 + 12))
    kline_rows: list[Any] = []
    kline_stmt = text(
        """
        SELECT date, stock_id, open, high, low, close, volume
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
                {"ed": as_of_d.isoformat(), "sd": kline_start.isoformat(), "sids": chunk},
            ).fetchall()
        )
    if not kline_rows:
        return []
    kdf = pd.DataFrame(kline_rows, columns=["date", "stock_id", "open", "high", "low", "close", "volume"])
    kdf["stock_id"] = kdf["stock_id"].astype(str)
    kdf["date"] = pd.to_datetime(kdf["date"], errors="coerce")
    for c in ("open", "high", "low", "close", "volume"):
        kdf[c] = pd.to_numeric(kdf[c], errors="coerce")
    valid_k = kdf["date"].notna().to_numpy()
    for c in ("open", "high", "low", "close", "volume"):
        arr = kdf[c].to_numpy(dtype=np.float64, na_value=np.nan)
        valid_k = valid_k & np.isfinite(arr) & (arr > 0.0)
    kdf = kdf.loc[valid_k]
    if kdf.empty:
        return []

    cust_map: dict[str, int] = {}
    cust_date_op = "<" if strict_pit else "<="
    cust_stmt = text(
        f"""
        WITH ranked AS (
          SELECT stock_id, people,
                 ROW_NUMBER() OVER (PARTITION BY stock_id ORDER BY date DESC) AS rn
          FROM custodian_shareholders
          WHERE stock_id IN :sids
            AND holding_shares_level = '17'
            AND date {cust_date_op} :ed
            AND people IS NOT NULL
            AND typeof(people) IN ('integer', 'real')
            AND ABS(people) < 9e999
        )
        SELECT stock_id, rn, people FROM ranked WHERE rn <= 2
        """
    ).bindparams(bindparam("sids", expanding=True))
    cust_tmp: dict[str, dict[int, int]] = {}
    for i in range(0, len(candidate_ids), 500):
        chunk = candidate_ids[i : i + 500]
        for r in db.execute(cust_stmt, {"sids": chunk, "ed": as_of_d.isoformat()}).fetchall():
            if r and r[0] is not None and r[2] is not None:
                p_val = _finite_float(r[2])
                if p_val is not None:
                    cust_tmp.setdefault(str(r[0]), {})[int(r[1])] = int(round(p_val))
    for sid, snap in cust_tmp.items():
        if 1 in snap and 2 in snap:
            cust_map[sid] = snap[1] - snap[2]

    name_map = _load_stock_name_map(db)
    result: List[dict] = []
    for stock_id, g in kdf.groupby("stock_id", sort=False):
        sid = str(stock_id)
        g = g.sort_values("date").tail(max(lookback + 5, 25))
        if strict_recency and (g.empty or g["date"].iloc[-1] != as_of_ts):
            continue
        if len(g) < max(10, lookback // 2):
            continue
        last_close = _finite_float(g["close"].iloc[-1])
        # Always compute true 20-session MA20 regardless of institutional lookback window.
        close_tail = g["close"].tail(20).to_numpy(dtype=np.float64)
        with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
            raw_ma20 = float(close_tail.mean()) if len(close_tail) else float("nan")
            if not math.isfinite(raw_ma20) and len(close_tail):
                raw_ma20 = float((close_tail / float(len(close_tail))).sum())
        ma20 = _finite_float(raw_ma20)
        if last_close is None or ma20 is None or ma20 <= 0 or last_close <= ma20:
            continue
        vol_tail = g["volume"].tail(lookback).to_numpy(dtype=np.float64)
        with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
            max_v = float(np.max(np.abs(vol_tail))) if len(vol_tail) else 0.0
            if max_v > 0.0 and math.isfinite(max_v):
                v_norm = vol_tail / max_v
                v_mean_n = float(v_norm.mean())
                v_std_n = float(v_norm.std(ddof=0))
                vol_cv = (
                    v_std_n / v_mean_n
                    if (math.isfinite(v_mean_n) and v_mean_n > 0.0 and math.isfinite(v_std_n))
                    else float("nan")
                )
            else:
                vol_cv = float("nan")
            above_ma20_pct = (last_close / ma20 - 1.0) * 100.0
        if not math.isfinite(vol_cv) or vol_cv >= 0.6 or not math.isfinite(above_ma20_pct):
            continue
        raw_net = inst_map.get(sid, 0.0)
        if not math.isfinite(raw_net):
            continue
        net_val = int(round(raw_net))
        result.append(
            {
                "stock_id": sid,
                "name": name_map.get(sid, ""),
                "net_10d": net_val,  # backward-compat alias for lookback-session cumulative lots
                "net_20d": net_val,  # accurate lookback/20d cumulative institutional net lots
                "lookback": int(lookback),
                "price_above_ma20_pct": round(above_ma20_pct, 2),
                "volume_stability": round(1.0 - vol_cv, 2),
                "custodian_change": cust_map.get(sid),
            }
        )

    result.sort(key=lambda r: (r["net_20d"], r["volume_stability"]), reverse=True)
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
    use_nature_cache: bool = True,
    strict_recency: bool = False,
) -> List[dict]:
    """
    關鍵分點（參考常見分點心法的可程式化版本）：
    1) 近 lookback 個交易日累積淨買超達 min_total_net 門檻
    2) 買盤集中度（Top3 淨買分點 / 全部淨買超分點合計）夠高
    3) 連續性（近 lookback 日中淨買日數夠多）
    4) 盡量避開隔日沖分點主導

    回傳依 key_score 由高到低排序。
    """
    as_of_d = _to_date(as_of)
    start = _safe_date_minus(as_of_d, max(25, lookback * 3 + 12))
    if stock_ids is not None:
        scoped_ids = list(dict.fromkeys(str(s).strip() for s in stock_ids if str(s).strip()))
        if not scoped_ids:
            return []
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
    df["tid"] = df["tid"].fillna("").astype(str)
    df["trader"] = df["trader"].fillna("").astype(str)
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    buy_s = pd.to_numeric(df["buy"], errors="coerce")
    sell_s = pd.to_numeric(df["sell"], errors="coerce")
    valid_c = (
        df["date"].notna().to_numpy()
        & np.isfinite(buy_s.to_numpy(dtype=np.float64, na_value=np.nan))
        & np.isfinite(sell_s.to_numpy(dtype=np.float64, na_value=np.nan))
    )
    df = df.loc[valid_c].copy()
    if df.empty:
        return []
    with np.errstate(over="ignore", invalid="ignore"):
        net_s = buy_s.loc[df.index].astype(float) - sell_s.loc[df.index].astype(float)
    df["net"] = net_s
    df = df[np.isfinite(df["net"].to_numpy(dtype=np.float64))]
    if df.empty:
        return []
    as_of_ts = pd.Timestamp(as_of_d)

    name_map = _load_stock_name_map(db)
    nature_cache: dict[str, str | None] | None = (
        dict(load_branch_nature_cache(db)) if use_nature_cache else None
    )
    pit_memo: dict[tuple[str, bool], str | None] = {}

    result: List[dict] = []
    for stock_id, g in df.groupby("stock_id", sort=False):
        sid = str(stock_id)
        g_valid = g[g["date"] <= as_of_ts]
        if g_valid.empty:
            continue
        recent_dates = sorted(g_valid["date"].dropna().unique())[-max(1, int(lookback)):]
        if strict_recency and (not recent_dates or recent_dates[-1] != as_of_ts):
            continue
        recent = g_valid[g_valid["date"].isin(recent_dates)]
        if recent.empty:
            continue

        with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
            by_date = recent.groupby("date")["net"].sum().sort_index()
            if by_date.empty:
                continue
            total_net = float(by_date.sum())
        if not math.isfinite(total_net) or total_net <= 0 or total_net < float(min_total_net):
            continue
        buy_days = int((by_date > 0).sum())
        active_days = int(len(by_date))
        if active_days < 1:
            continue

        with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
            by_branch = recent.groupby(["tid", "trader"])["net"].sum().sort_values(ascending=False)
            if by_branch.empty:
                continue
            positive_branches = by_branch[by_branch > 0]
            total_positive_buy_net = float(positive_branches.sum()) if len(positive_branches) else 0.0
            top_buy = positive_branches.head(3)
            top_buy_net = float(top_buy.sum()) if len(top_buy) else 0.0
        if not math.isfinite(top_buy_net) or top_buy_net <= 0 or not math.isfinite(total_positive_buy_net) or total_positive_buy_net <= 0:
            continue
        with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
            # Divide top-3 positive buy net by total positive buy net (never buyers - sellers),
            # preventing 77%+ of stocks from falsely saturating at 1.0.
            concentration = min(1.0, top_buy_net / max(total_positive_buy_net, 1e-9))
        if not math.isfinite(concentration):
            continue
        below_concentration = concentration < min_concentration

        (top_tid, top_name), top_net = by_branch.index[0], float(by_branch.iloc[0])
        if not math.isfinite(top_net):
            continue
        top_tid_str = str(top_tid)
        top_name_str = str(top_name or "")
        if use_nature_cache:
            top_nature = classify_branch_from_history(
                db,
                top_tid_str,
                lookback_days=60,
                persist=False,
                nature_cache=nature_cache,
                trader_name=top_name_str,
                as_of=as_of_d,
                use_nature_cache=True,
            )
        else:
            memo_key = (
                top_tid_str,
                any(marker in top_name_str for marker in _FOREIGN_CHANNEL_MARKERS),
            )
            if memo_key in pit_memo:
                top_nature = pit_memo[memo_key]
            else:
                top_nature = classify_branch_from_history(
                    db,
                    top_tid_str,
                    lookback_days=60,
                    persist=False,
                    nature_cache=None,
                    trader_name=top_name_str,
                    as_of=as_of_d,
                    use_nature_cache=False,
                )
                pit_memo[memo_key] = top_nature
        is_next_day = top_nature == NATURE_NEXT_DAY

        continuity_score = (buy_days / max(active_days, 1)) * 100.0
        net_score = min(100.0, total_net / max(min_total_net, 1) * 18.0)
        concentration_score = concentration * 100.0
        next_day_penalty = 35.0 if is_next_day else 0.0
        threshold_penalty = 20.0 if below_concentration else 0.0
        key_score = round(
            continuity_score * 0.35
            + concentration_score * 0.35
            + net_score * 0.30
            - next_day_penalty,
            2,
        )
        key_score = round(key_score - threshold_penalty, 2)
        if not math.isfinite(key_score) or key_score <= 0:
            continue

        reason = (
            f"連續買超日 {buy_days}/{active_days}、"
            f"Top3 買盤佔比 {concentration*100:.1f}% 、"
            f"累積淨買 {int(round(total_net))} 張"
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
                "total_net": int(round(total_net)),
                "top3_concentration": round(concentration, 4),
                "top_branch_id": str(top_tid),
                "top_branch_name": top_name or "",
                "top_branch_net": int(round(top_net)),
                "top_branch_nature": top_nature,
                "next_day_risk": bool(is_next_day),
                "below_min_total_net": False,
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
