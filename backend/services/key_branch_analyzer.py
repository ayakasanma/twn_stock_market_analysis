# backend/services/key_branch_analyzer.py
# ---------------------------------------------------------------------------
# 個股關鍵分點回測分析：依照「權證小哥」籌碼心法，對單一股票回看每個分點的
# 歷史買賣行為，萃取「真正關鍵的分點」。
#
# 參考來源（專案 docs 資料夾）：
#   - docs/籌碼好研究報告.md
#   - docs/籌碼分類研究報告.md
#
# 主要指標（皆可由 daily_chip + kline_technical 現有資料計算）：
#   1. 隔日沖率 overnight_flip_rate
#        = Σ min(buy_t, sell_{t+1}) / Σ buy_t   （參考門檻 >= 0.70 視為隔日沖）
#   2. 前瞻報酬 forward_return
#        對每個「該分點買超」事件 t，算 close[t+L]/close[t]-1（L = 5, 10）
#        取平均 -> edge_t5 / edge_t10；取 >0 比例 -> win_rate_t5 / win_rate_t10
#   3. 近成本分數 near_cost_score
#        = 1 - |close_now - branch_vwap| / branch_vwap
#        （若仍在分點均價附近，表示「這個分點還有戲」）
#   4. 近期淨買 net_recent / net_full：短期動能 + 全樣本累積
#   5. 集中度 top1_conc、top3_conc（在該股票所有分點淨買中該分點佔比）
#   6. 綜合 key_score：依文件加權分數給出「真正關鍵」排序
# ---------------------------------------------------------------------------
from __future__ import annotations

from bisect import bisect_right
import math
from datetime import date, datetime, timedelta
from typing import Any, Optional
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.services.branch_classifier import (
    NATURE_NEXT_DAY,
    classify_branch_from_history,
    load_branch_nature_cache,
)
from backend.services.entry_signal import build_entry_signals

_TAIPEI_TZ = ZoneInfo("Asia/Taipei")

# --- 文件建議的預設閾值 --------------------------------------------------------
OVERNIGHT_FLIP_STRONG = 0.70       # >= 視為隔日沖分點（docs）
OVERNIGHT_FLIP_MODERATE = 0.50     # 半隔日沖
DEFAULT_LOOKBACK_DAYS = 180        # 單股回測的預設歷史視窗（日曆日）
DEFAULT_FWD_DAYS = (5, 10)         # T+5, T+10 前瞻
MIN_BRANCH_EVENTS = 8              # 至少 8 次有效事件才可標成關鍵
RECENT_WINDOW_DAYS = 20            # 「近期」動能視窗
NEAR_COST_RANGE_PCT = 0.08         # 偏離分點均價 8% 內視為仍具有效成本參考


def _taipei_today() -> date:
    return datetime.now(_TAIPEI_TZ).date()


def _to_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()


def _load_stock_branch_df(
    db: Session,
    stock_id: str,
    start: date,
    end: date,
) -> pd.DataFrame:
    rows = db.execute(
        text(
            """
            SELECT date, securities_trader_id, securities_trader, price, buy, sell
            FROM daily_chip
            WHERE stock_id = :sid AND date BETWEEN :sd AND :ed
            ORDER BY date
            """
        ),
        {"sid": stock_id, "sd": start.isoformat(), "ed": end.isoformat()},
    ).fetchall()
    if not rows:
        return pd.DataFrame(
            columns=["date", "tid", "trader", "price", "buy", "sell", "net"]
        )
    df = pd.DataFrame(
        rows, columns=["date", "tid", "trader", "price", "buy", "sell"]
    )
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    buy_s = pd.to_numeric(df["buy"], errors="coerce")
    sell_s = pd.to_numeric(df["sell"], errors="coerce")
    valid = (
        df["date"].notna().to_numpy()
        & np.isfinite(buy_s.to_numpy(dtype=np.float64, na_value=np.nan))
        & np.isfinite(sell_s.to_numpy(dtype=np.float64, na_value=np.nan))
    )
    df = df.loc[valid].copy()
    if df.empty:
        return pd.DataFrame(
            columns=["date", "tid", "trader", "price", "buy", "sell", "net"]
        )
    df["buy"] = buy_s.loc[df.index].astype(float)
    df["sell"] = sell_s.loc[df.index].astype(float)
    with np.errstate(over="ignore", invalid="ignore"):
        df["net"] = df["buy"] - df["sell"]
    df = df[np.isfinite(df["net"].to_numpy(dtype=np.float64))].copy()
    df["tid"] = df["tid"].astype(str)
    df["trader"] = df["trader"].fillna("").astype(str)
    return df


def _load_kline_df(
    db: Session,
    stock_id: str,
    start: date,
    end: date,
) -> pd.DataFrame:
    rows = db.execute(
        text(
            """
            SELECT date, open, high, low, close, volume
            FROM kline_technical
            WHERE stock_id = :sid AND date BETWEEN :sd AND :ed
              AND open IS NOT NULL AND high IS NOT NULL AND low IS NOT NULL AND close IS NOT NULL
              AND open > 0 AND high > 0 AND low > 0 AND close > 0
              AND volume IS NOT NULL AND volume > 0
            ORDER BY date
            """
        ),
        {"sid": stock_id, "sd": start.isoformat(), "ed": end.isoformat()},
    ).fetchall()
    if not rows:
        return pd.DataFrame(
            columns=["open", "high", "low", "close", "volume"],
            index=pd.DatetimeIndex([], name="date"),
        )
    df = pd.DataFrame(rows, columns=["date", "open", "high", "low", "close", "volume"])
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    for col in ("open", "high", "low", "close", "volume"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    valid = df["date"].notna().to_numpy()
    for col in ("open", "high", "low", "close", "volume"):
        arr = df[col].to_numpy(dtype=np.float64, na_value=np.nan)
        valid = valid & np.isfinite(arr) & (arr > 0.0)
    df = df.loc[valid].copy()
    if df.empty:
        return pd.DataFrame(
            columns=["open", "high", "low", "close", "volume"],
            index=pd.DatetimeIndex([], name="date"),
        )
    df = df.drop_duplicates(subset=["date"], keep="last")
    return df.set_index("date").sort_index()


def _overnight_flip_rate(branch_df: pd.DataFrame) -> tuple[Optional[float], int]:
    """對單一分點算隔日沖率：Σ min(buy_t, sell_{t+1}) / Σ buy_t。"""
    if branch_df.empty:
        return None, 0
    g = branch_df.sort_values("date").reset_index(drop=True)
    buys = g["buy"].to_numpy(dtype=float)
    sells = g["sell"].to_numpy(dtype=float)
    dates = g["date"].dt.date.tolist()
    with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
        fin_b = buys[np.isfinite(buys)]
        fin_s = sells[np.isfinite(sells)]
        max_b = float(np.max(np.abs(fin_b))) if len(fin_b) else 0.0
        max_s = float(np.max(np.abs(fin_s))) if len(fin_s) else 0.0
        max_val = max(max_b, max_s)
        scale = max_val if (math.isfinite(max_val) and max_val > 1e100) else 1.0
        b_scaled = buys / scale if scale != 1.0 else buys
        s_scaled = sells / scale if scale != 1.0 else sells
        flip_sum = 0.0
        buy_sum = 0.0
        sample = 0
        for i in range(len(dates) - 1):
            # 僅接受真正相鄰交易日（次日或週五→週一），避免把週一買週五賣之多日波段誤判為隔日沖。
            if not _is_consecutive_trading_pair(dates[i], dates[i + 1], None):
                continue
            bi = float(b_scaled[i])
            sn = float(s_scaled[i + 1])
            if not (math.isfinite(bi) and math.isfinite(sn)) or bi <= 0.0:
                continue
            flip_sum += min(bi, max(0.0, sn))
            buy_sum += bi
            sample += 1
        if not (math.isfinite(flip_sum) and math.isfinite(buy_sum)) or buy_sum <= 0.0 or sample == 0:
            return None, 0
        rate = float(flip_sum / buy_sum)
        if not math.isfinite(rate):
            return None, 0
        return rate, sample


def _branch_vwap(branch_df: pd.DataFrame, kline: pd.DataFrame) -> Optional[float]:
    """以 daily_chip.price（若有）或當日 K 線中價，依該分點買超量加權算均價。"""
    if branch_df.empty:
        return None
    g = branch_df[branch_df["buy"] > branch_df["sell"]]
    if g.empty:
        return None
    prices: list[float] = []
    weights: list[float] = []
    k_index = kline.index
    for _, row in g.iterrows():
        raw_p = row["price"]
        p: float | None = None
        if raw_p is not None:
            try:
                cand = float(raw_p)
                if math.isfinite(cand) and cand > 0:
                    p = cand
            except (TypeError, ValueError):
                p = None
        if p is None and row["date"] in k_index:
            r = kline.loc[row["date"]]
            if isinstance(r, pd.DataFrame):
                r = r.iloc[-1]
            cand = (float(r["high"]) + float(r["low"]) + float(r["close"])) / 3.0
            if math.isfinite(cand) and cand > 0:
                p = cand
        if p is None or not math.isfinite(p) or p <= 0:
            continue
        net = float(row["buy"] - row["sell"])
        if not math.isfinite(net) or net <= 0:
            continue
        prices.append(p)
        weights.append(net)
    if not prices:
        return None
    total_w = sum(weights)
    if total_w <= 0:
        return None
    vwap = sum(p * w for p, w in zip(prices, weights)) / total_w
    return vwap if math.isfinite(vwap) and vwap > 0 else None


def _forward_return(
    event_date: pd.Timestamp, kline: pd.DataFrame, days: int
) -> Optional[float]:
    """從事件日之「下一根」K 線收盤買進，持有 days 個交易日後計算報酬。"""
    if kline.empty:
        return None
    idx = kline.index
    entry = int(idx.searchsorted(event_date, side="right"))
    exit_ = entry + int(days)
    if entry < 0 or exit_ >= len(idx):
        return None
    try:
        e_close = float(kline.iloc[entry]["close"])
        x_close = float(kline.iloc[exit_]["close"])
        if not (math.isfinite(e_close) and math.isfinite(x_close)) or e_close <= 0 or x_close <= 0:
            return None
        return (x_close - e_close) / e_close
    except Exception:
        return None


def _evaluate_branch_events(
    branch_df: pd.DataFrame,
    kline: pd.DataFrame,
    fwd_days: tuple[int, ...],
    min_net_ratio: float = 0.003,
) -> dict[str, Any]:
    """
    對一個分點的每筆「顯著買超」事件做事件研究。
    顯著買超：該分點當日 net > 當日成交量 * min_net_ratio（0.3% 預設，去掉零星雜訊）。
    """
    if branch_df.empty or kline.empty:
        return {"events": 0}
    returns: dict[int, list[float]] = {d: [] for d in fwd_days}
    event_count = 0
    k_index = kline.index
    for _, row in branch_df.iterrows():
        if row["buy"] <= 0 or row["net"] <= 0:
            continue
        d = row["date"]
        if d in k_index:
            vol_entry = kline.loc[d, "volume"]
            if isinstance(vol_entry, pd.Series):
                vol_entry = vol_entry.iloc[-1]
            vol = float(vol_entry)
            if vol > 0 and row["net"] < vol * min_net_ratio:
                continue
        event_count += 1
        for L in fwd_days:
            r = _forward_return(d, kline, L)
            if r is not None and math.isfinite(r):
                returns[L].append(r)
    out: dict[str, Any] = {"events": event_count}
    for L in fwd_days:
        arr = returns[L]
        if arr:
            n_arr = len(arr)
            avg = sum(arr) / n_arr
            if not math.isfinite(avg):
                avg = sum(x / n_arr for x in arr)
            edge = avg * 100.0 if math.isfinite(avg) else float("nan")
            win = sum(1 for x in arr if x > 0) / n_arr
            out[f"edge_t{L}"] = round(edge, 3) if math.isfinite(edge) else None
            out[f"win_rate_t{L}"] = round(win * 100, 2)
            out[f"samples_t{L}"] = n_arr
        else:
            out[f"edge_t{L}"] = None
            out[f"win_rate_t{L}"] = None
            out[f"samples_t{L}"] = 0
    return out


def _recent_net(branch_df: pd.DataFrame, cutoff: pd.Timestamp) -> float:
    g = branch_df[branch_df["date"] > cutoff]
    if g.empty:
        return 0.0
    with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
        val = float(g["net"].sum())
    return val if math.isfinite(val) else 0.0


def _recent_activity(
    branch_df: pd.DataFrame,
    as_of: date,
    recent_5_dates: set[pd.Timestamp] | None = None,
    recent_20_dates: set[pd.Timestamp] | None = None,
) -> dict[str, Any]:
    if branch_df.empty:
        return {}
    ordered = branch_df.sort_values("date")
    last = ordered.iloc[-1]
    if recent_5_dates:
        recent_5 = ordered[ordered["date"].isin(recent_5_dates)]
    else:
        recent_5 = ordered[ordered["date"] > pd.Timestamp(as_of - timedelta(days=9))]
    if recent_20_dates:
        recent_20 = ordered[ordered["date"].isin(recent_20_dates)]
    else:
        recent_20 = ordered[ordered["date"] > pd.Timestamp(as_of - timedelta(days=32))]
    streak = 0
    streak_side = None
    for value in reversed(ordered["net"].tolist()):
        side = "buy" if value > 0 else "sell" if value < 0 else None
        if side is None:
            if streak:
                break
            continue
        if streak_side is None:
            streak_side = side
        if side != streak_side:
            break
        streak += 1
    with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
        r5_sum = float(recent_5["net"].sum()) if not recent_5.empty else 0.0
        r20_sum = float(recent_20["net"].sum()) if not recent_20.empty else 0.0
    last_net = float(last["net"])
    return {
        "recent_5d_net": int(round(r5_sum)) if math.isfinite(r5_sum) else 0,
        "recent_20d_net": int(round(r20_sum)) if math.isfinite(r20_sum) else 0,
        "recent_5d_buy_days": int((recent_5["net"] > 0).sum()) if not recent_5.empty else 0,
        "recent_5d_sell_days": int((recent_5["net"] < 0).sum()) if not recent_5.empty else 0,
        "latest_activity_date": str(last["date"].date()),
        "latest_net": int(round(last_net)) if math.isfinite(last_net) else 0,
        "activity_streak": streak,
        "activity_streak_side": streak_side,
    }


def _branch_history(branch_df: pd.DataFrame, limit: int = 60) -> list[dict[str, Any]]:
    if branch_df.empty:
        return []
    with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
        daily = (
            branch_df.groupby("date", as_index=False)
            .agg({"buy": "sum", "sell": "sum"})
            .sort_values("date")
            .tail(max(5, int(limit)))
        )
    out: list[dict[str, Any]] = []
    for _, row in daily.iterrows():
        b_v = float(row["buy"])
        s_v = float(row["sell"])
        n_v = b_v - s_v
        if not (math.isfinite(b_v) and math.isfinite(s_v) and math.isfinite(n_v)):
            continue
        out.append(
            {
                "date": str(row["date"].date()),
                "buy": int(round(b_v)),
                "sell": int(round(s_v)),
                "net": int(round(n_v)),
            }
        )
    return out


def _build_recent_battle(
    results: list[dict[str, Any]],
    market_volume_5d: float,
    coverage_days: int,
) -> dict[str, Any]:
    if not math.isfinite(market_volume_5d) or market_volume_5d < 0.0:
        market_volume_5d = 0.0
    coverage_factor = min(1.0, max(0.0, float(coverage_days) / 5.0))

    def enrich(row: dict[str, Any]) -> None:
        net = abs(float(row.get("recent_5d_net") or 0))
        if not math.isfinite(net):
            net = 0.0
        volume_pct = net / market_volume_5d * 100.0 if market_volume_5d > 0 else 0.0
        if not math.isfinite(volume_pct):
            volume_pct = 0.0
        confidence = float(row.get("confidence_score") or 0) / 100.0
        weighted_key = float(row.get("key_score") or 0) * confidence
        # Symmetric quality for battle: excludes the ±5 recent_net tilt and avoids
        # crushing sell-dominant branches that lack historical buy-event samples.
        battle_base = float(row.get("battle_quality_score") if row.get("battle_quality_score") is not None else (row.get("key_score") or 40.0))
        volume_component = min(volume_pct / 5.0, 1.0) * 100.0
        row["market_volume_pct"] = round(volume_pct, 3)
        row["weighted_key_score"] = round(weighted_key, 2)
        row["strength_score"] = round(0.60 * volume_component + 0.40 * battle_base, 2)

    for row in results:
        enrich(row)

    buyers = [row for row in results if int(row.get("recent_5d_net") or 0) > 0]
    sellers = [row for row in results if int(row.get("recent_5d_net") or 0) < 0]

    def _side_total(rows: list[dict[str, Any]]) -> float:
        tot = 0.0
        for row in rows:
            v = abs(float(row.get("recent_5d_net") or 0))
            if math.isfinite(v) and v > 0:
                tot += v
        return tot if math.isfinite(tot) else 0.0

    total_buyers = _side_total(buyers)
    total_sellers = _side_total(sellers)
    total_both = total_buyers + total_sellers

    def side_summary(rows: list[dict[str, Any]], side: str) -> dict[str, Any]:
        values = [(row, abs(float(row.get("recent_5d_net") or 0))) for row in rows]
        values = [(row, value) for row, value in values if math.isfinite(value) and value > 0]
        total = sum(value for _, value in values)
        if not math.isfinite(total):
            total = 0.0
        market_pct = total / market_volume_5d * 100.0 if market_volume_5d > 0 else 0.0
        if not math.isfinite(market_pct):
            market_pct = 0.0
        concentration = max((value for _, value in values), default=0.0) / total * 100.0 if total else 0.0
        weighted_key = (
            sum(float(row.get("weighted_key_score") or 0) * value for row, value in values) / total
            if total
            else 0.0
        )
        if not math.isfinite(weighted_key):
            weighted_key = 0.0
        weighted_battle_quality = (
            sum(
                float(
                    row.get("battle_quality_score")
                    if row.get("battle_quality_score") is not None
                    else (row.get("key_score") or 40.0)
                )
                * value
                for row, value in values
            )
            / total
            if total
            else 0.0
        )
        if not math.isfinite(weighted_battle_quality):
            weighted_battle_quality = 0.0
        # Widen market-volume saturation to 15% and blend relative buyer-vs-seller share
        # so equal volume/quality produces an unbiased tie rather than saturating both sides at 5%.
        activity_score = min(market_pct / 15.0, 1.0) * 100.0
        relative_share = (total / total_both * 100.0) if total_both > 0 else 0.0
        raw_score = (
            0.40 * activity_score
            + 0.30 * relative_share
            + 0.20 * weighted_battle_quality
            + 0.10 * concentration
        )
        score = raw_score * coverage_factor
        top = max(values, key=lambda item: item[1], default=(None, 0.0))[0]
        return {
            "side": side,
            "score": round(score, 1),
            "total_lots": int(round(total)),
            "market_volume_pct": round(market_pct, 3),
            "concentration_pct": round(concentration, 1),
            "weighted_key_score": round(weighted_key, 1),
            "top_branch": (
                {
                    "securities_trader_id": top.get("securities_trader_id"),
                    "securities_trader": top.get("securities_trader"),
                    "net": int(top.get("recent_5d_net") or 0),
                }
                if top
                else None
            ),
        }

    buyer_summary = side_summary(buyers, "buyers")
    seller_summary = side_summary(sellers, "sellers")
    gap = float(buyer_summary["score"]) - float(seller_summary["score"])
    if coverage_days < 3:
        winner = "insufficient"
        conclusion = f"最近 5 個交易日僅有 {coverage_days} 日分點資料，暫不判定買賣方勝負。"
    elif gap >= 7:
        winner = "buyers"
        conclusion = "近 5 日買方在量能占比、相對淨額比重與去偏分點品質加權後勝出，短線承接較強。"
    elif gap <= -7:
        winner = "sellers"
        conclusion = "近 5 日賣方在量能占比、相對淨額比重與去偏分點品質加權後勝出，短線賣壓較強。"
    else:
        winner = "balanced"
        conclusion = "近 5 日買賣方加權強度接近，暫無明確主導方。"
    return {
        "window": "latest_5_trading_days",
        "market_volume_lots": int(round(market_volume_5d)),
        "coverage_days": int(coverage_days),
        "coverage_pct": round(coverage_factor * 100.0, 1),
        "buyers": buyer_summary,
        "sellers": seller_summary,
        "winner": winner,
        "score_gap": round(abs(gap), 1),
        "conclusion": conclusion,
        "method": "強度 =（40% 分點淨額占全股量能[15%上限] + 30% 買賣相對淨額占比 + 20% 去偏分點品質 + 10% 主導分點集中度）×五日資料覆蓋率；少於 3 日不判定勝負。",
    }


def _compose_key_score(stats: dict[str, Any]) -> tuple[float, list[str]]:
    """
    綜合分數（0~100）— 權證小哥心法參數版本（含超額報酬去漂移）。
    - 前瞻超額報酬 edge_t5 / edge_t10 正向 -> 加分
    - 勝率 >55% 額外加分
    - 隔日沖率 >= 0.7 大扣分；0.5~0.7 小扣分
    - 近期淨買正向 -> 加分
    - 近成本分數 -> 加分（避免把舊爆量早就離場的分點誤列）
    - 單一分點同側佔比 top3_conc 高（>= 8% / 15%） -> 加分
    - 事件樣本 < 8 -> 大扣且不可列為關鍵
    """
    reasons: list[str] = []
    score = 40.0

    e5 = stats.get("edge_t5")
    e10 = stats.get("edge_t10")
    w5 = stats.get("win_rate_t5")
    w10 = stats.get("win_rate_t10")
    ev = stats.get("events") or 0
    of = stats.get("overnight_flip_rate")
    recent = stats.get("recent_net") or 0.0
    total_net = stats.get("total_net") or 0.0
    conc = stats.get("top3_conc") or 0.0
    near_cost = stats.get("near_cost_score")

    reliability = min(1.0, float(ev) / 12.0)
    stats["reliability"] = reliability

    # Bayesian-style shrinkage: small samples cannot dominate key score.
    if e5 is not None and math.isfinite(float(e5)):
        effective_e5 = float(e5) * reliability
        score += max(min(effective_e5 * 1.0, 12.0), -12.0)
        if e5 >= 1.5 and ev >= MIN_BRANCH_EVENTS:
            reasons.append(f"T+5 超額報酬 {e5:+.2f}%")
    if e10 is not None and math.isfinite(float(e10)):
        effective_e10 = float(e10) * reliability
        score += max(min(effective_e10 * 0.65, 10.0), -10.0)
        if e10 >= 2.5 and ev >= MIN_BRANCH_EVENTS:
            reasons.append(f"T+10 超額報酬 {e10:+.2f}%")

    # 勝率（相對於個股基準漂移之超額勝率）
    if w5 is not None and w5 >= 55 and (stats.get("samples_t5") or 0) >= MIN_BRANCH_EVENTS:
        score += 7.0
        reasons.append(f"T+5 超額勝率 {w5:.1f}%")
    if w10 is not None and w10 >= 55 and (stats.get("samples_t10") or 0) >= MIN_BRANCH_EVENTS:
        score += 4.0

    # 隔日沖率懲罰
    flip_penalty = 0.0
    if of is not None:
        if of >= OVERNIGHT_FLIP_STRONG:
            flip_penalty = -25.0
            score += flip_penalty
            reasons.append(f"隔日沖率 {of*100:.0f}%（扣）")
        elif of >= OVERNIGHT_FLIP_MODERATE:
            flip_penalty = -10.0
            score += flip_penalty
            reasons.append(f"半隔日沖 {of*100:.0f}%（扣）")

    # 單一分點佔同側總淨額集中度（已修正分母並校準門檻 8% / 15%）
    conc_bonus = 0.0
    if conc >= 0.08:
        conc_bonus += 4.0
    if conc >= 0.15:
        conc_bonus += 3.0
    score += conc_bonus

    # Symmetric battle quality (excludes ±5 recent_net tilt and avoids penalizing
    # pure sell-side branches for lacking historical buy-event samples).
    battle_quality = 40.0 + flip_penalty + conc_bonus
    if ev >= MIN_BRANCH_EVENTS:
        if e5 is not None and math.isfinite(float(e5)):
            battle_quality += max(min(float(e5) * reliability * 0.8, 10.0), -10.0)
        if e10 is not None and math.isfinite(float(e10)):
            battle_quality += max(min(float(e10) * reliability * 0.5, 8.0), -8.0)
    stats["battle_quality_score"] = round(max(0.0, min(100.0, battle_quality)), 2)

    # 近期動能（僅用於 key_score 排序，不注入 battle_quality_score）
    if recent > 0:
        score += 5.0
        reasons.append(f"近期淨買 {int(recent)}")
    elif recent < 0:
        score -= 5.0
        reasons.append("近期由買轉賣" if total_net > 0 else f"近期淨賣 {abs(int(recent))}")

    # 近成本
    if near_cost is not None and near_cost >= 1 - NEAR_COST_RANGE_PCT:
        score += 4.0
        reasons.append("股價仍在分點均價附近")

    # Sample confidence is an explicit score component, not a footnote.
    if ev < MIN_BRANCH_EVENTS:
        score -= 20.0
        reasons.append(f"樣本僅 {ev} 次，不列關鍵")
    elif ev >= 16:
        score += 6.0
        reasons.append(f"樣本 {ev} 次")
    else:
        score += 3.0

    score = max(0.0, min(100.0, score))
    return round(score, 2), reasons


def _parse_fast_dt(raw_d: Any, memo: dict[Any, datetime | None]) -> datetime | None:
    if raw_d in memo:
        return memo[raw_d]
    parsed: datetime | None = None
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
    memo[raw_d] = parsed
    return parsed


def _coerce_finite_float(raw: Any) -> float | None:
    if type(raw) is int or type(raw) is float:
        fv = float(raw)
        return fv if math.isfinite(fv) else None
    if raw is None:
        return None
    try:
        fv = float(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    return fv if math.isfinite(fv) else None


def _load_stock_branch_groups(
    db: Session,
    stock_id: str,
    start: date,
    end: date,
) -> tuple[dict[str, list[tuple[datetime, str, Any, float, float, float]]], set[datetime], float]:
    rows = db.execute(
        text(
            """
            SELECT date, securities_trader_id, securities_trader, price, buy, sell
            FROM daily_chip
            WHERE stock_id = :sid AND date BETWEEN :sd AND :ed
            ORDER BY date
            """
        ),
        {"sid": stock_id, "sd": start.isoformat(), "ed": end.isoformat()},
    ).fetchall()
    if not rows:
        return {}, set(), 0.0
    date_memo: dict[Any, datetime | None] = {}
    groups: dict[str, list[tuple[datetime, str, Any, float, float, float]]] = {}
    all_dates: set[datetime] = set()
    total_activity = 0.0
    for raw_d, raw_tid, raw_trader, raw_price, raw_buy, raw_sell in rows:
        dt = _parse_fast_dt(raw_d, date_memo)
        if dt is None:
            continue
        b_f = _coerce_finite_float(raw_buy)
        if b_f is None:
            continue
        s_f = _coerce_finite_float(raw_sell)
        if s_f is None:
            continue
        net_f = b_f - s_f
        if not math.isfinite(net_f):
            continue
        tid_s = str(raw_tid)
        if raw_trader is None or (isinstance(raw_trader, float) and math.isnan(raw_trader)):
            trader_s = ""
        else:
            trader_s = str(raw_trader)
        groups.setdefault(tid_s, []).append((dt, trader_s, raw_price, b_f, s_f, net_f))
        all_dates.add(dt)
        total_activity += abs(net_f)
    return groups, all_dates, total_activity


def _build_kline_lookup_from_rows(
    rows: list[tuple[Any, Any, Any, Any, Any, Any]],
    start_dt: datetime,
    end_dt: datetime,
) -> tuple[list[datetime], list[float], list[float], dict[datetime, float], dict[datetime, float]]:
    if not rows:
        return [], [], [], {}, {}
    date_memo: dict[Any, datetime | None] = {}
    by_dt: dict[datetime, tuple[float, float, float, float]] = {}
    for raw_d, raw_o, raw_h, raw_l, raw_c, raw_v in rows:
        dt = _parse_fast_dt(raw_d, date_memo)
        if dt is None or dt < start_dt or dt > end_dt:
            continue
        o_f = _coerce_finite_float(raw_o)
        h_f = _coerce_finite_float(raw_h)
        l_f = _coerce_finite_float(raw_l)
        c_f = _coerce_finite_float(raw_c)
        v_f = _coerce_finite_float(raw_v)
        if (
            o_f is None or o_f <= 0.0
            or h_f is None or h_f <= 0.0
            or l_f is None or l_f <= 0.0
            or c_f is None or c_f <= 0.0
            or v_f is None or v_f <= 0.0
        ):
            continue
        by_dt[dt] = (h_f, l_f, c_f, v_f)
    if not by_dt:
        return [], [], [], {}, {}
    kline_dates = sorted(by_dt)
    kline_closes: list[float] = []
    kline_vols: list[float] = []
    kline_vol_by_dt: dict[datetime, float] = {}
    kline_mid_by_dt: dict[datetime, float] = {}
    for dt in kline_dates:
        h_f, l_f, c_f, v_f = by_dt[dt]
        kline_closes.append(c_f)
        kline_vols.append(v_f)
        kline_vol_by_dt[dt] = v_f
        kline_mid_by_dt[dt] = (h_f + l_f + c_f) / 3.0
    return kline_dates, kline_closes, kline_vols, kline_vol_by_dt, kline_mid_by_dt


def _load_kline_lookup(
    db: Session,
    stock_id: str,
    start: date,
    end: date,
    prefetched_bars: list[dict[str, Any]] | None = None,
) -> tuple[list[datetime], list[float], list[float], dict[datetime, float], dict[datetime, float]]:
    start_dt = datetime(start.year, start.month, start.day)
    end_dt = datetime(end.year, end.month, end.day)
    if prefetched_bars:
        first_raw = prefetched_bars[0].get("date") if isinstance(prefetched_bars[0], dict) else None
        first_dt = _parse_fast_dt(first_raw, {}) if first_raw is not None else None
        if first_dt is not None and first_dt <= start_dt:
            bar_rows = [
                (
                    b.get("date"),
                    b.get("open"),
                    b.get("high"),
                    b.get("low"),
                    b.get("close"),
                    b.get("volume"),
                )
                for b in prefetched_bars
                if isinstance(b, dict)
            ]
            return _build_kline_lookup_from_rows(bar_rows, start_dt, end_dt)
    rows = db.execute(
        text(
            """
            SELECT date, open, high, low, close, volume
            FROM kline_technical
            WHERE stock_id = :sid AND date BETWEEN :sd AND :ed
              AND open IS NOT NULL AND high IS NOT NULL AND low IS NOT NULL AND close IS NOT NULL
              AND open > 0 AND high > 0 AND low > 0 AND close > 0
              AND volume IS NOT NULL AND volume > 0
            ORDER BY date
            """
        ),
        {"sid": stock_id, "sd": start.isoformat(), "ed": end.isoformat()},
    ).fetchall()
    return _build_kline_lookup_from_rows(rows, start_dt, end_dt)


def _is_consecutive_trading_pair(
    d0: date,
    d1: date,
    kline_date_idx: dict[date, int] | None,
) -> bool:
    if d1 <= d0:
        return False
    if kline_date_idx is not None:
        i0 = kline_date_idx.get(d0)
        i1 = kline_date_idx.get(d1)
        if i0 is not None and i1 is not None:
            return (i1 - i0) == 1
    # Fallback when K-line calendar is absent: accept next calendar day or Friday -> Monday.
    gap = (d1 - d0).days
    if gap == 1:
        return True
    if d0.weekday() == 4 and d1.weekday() == 0 and gap == 3:
        return True
    return False


def _fast_overnight_flip_rate(
    rows_g: list[tuple[datetime, str, Any, float, float, float]],
    kline_date_idx: dict[date, int] | None = None,
) -> tuple[Optional[float], int]:
    n = len(rows_g)
    if n < 2:
        return None, 0
    max_val = 0.0
    for row in rows_g:
        ab = abs(row[3])
        if ab > max_val:
            max_val = ab
        as_ = abs(row[4])
        if as_ > max_val:
            max_val = as_
    scale = max_val if (math.isfinite(max_val) and max_val > 1e100) else 1.0
    flip_sum = 0.0
    buy_sum = 0.0
    sample = 0
    for i in range(n - 1):
        d0 = rows_g[i][0].date()
        d1 = rows_g[i + 1][0].date()
        if not _is_consecutive_trading_pair(d0, d1, kline_date_idx):
            continue
        bi = rows_g[i][3] / scale if scale != 1.0 else rows_g[i][3]
        sn = rows_g[i + 1][4] / scale if scale != 1.0 else rows_g[i + 1][4]
        if not (math.isfinite(bi) and math.isfinite(sn)) or bi <= 0.0:
            continue
        flip_sum += min(bi, max(0.0, sn))
        buy_sum += bi
        sample += 1
    if not (math.isfinite(flip_sum) and math.isfinite(buy_sum)) or buy_sum <= 0.0 or sample == 0:
        return None, 0
    rate = float(flip_sum / buy_sum)
    if not math.isfinite(rate):
        return None, 0
    return rate, sample


def _fast_branch_vwap(
    rows_g: list[tuple[datetime, str, Any, float, float, float]],
    kline_mid_by_dt: dict[datetime, float],
) -> Optional[float]:
    weighted_sum = 0.0
    total_w = 0.0
    has_any = False
    for dt, _trader, raw_p, buy_f, sell_f, _net_f in rows_g:
        if buy_f <= sell_f:
            continue
        p: float | None = None
        if raw_p is not None:
            cand = _coerce_finite_float(raw_p)
            if cand is not None and cand > 0.0:
                p = cand
        if p is None:
            cand_mid = kline_mid_by_dt.get(dt)
            if cand_mid is not None and math.isfinite(cand_mid) and cand_mid > 0.0:
                p = cand_mid
        if p is None or not math.isfinite(p) or p <= 0.0:
            continue
        net = buy_f - sell_f
        if not math.isfinite(net) or net <= 0.0:
            continue
        weighted_sum += p * net
        total_w += net
        has_any = True
    if not has_any or total_w <= 0.0:
        return None
    vwap = weighted_sum / total_w
    return vwap if math.isfinite(vwap) and vwap > 0.0 else None


def _compute_stock_baseline_forward_returns(
    kline_closes: list[float],
    fwd_days: tuple[int, ...],
) -> dict[int, float]:
    """Compute unconditional average T+L forward return over the stock's own lookback window."""
    n_kline = len(kline_closes)
    baselines: dict[int, float] = {}
    for L in fwd_days:
        step = int(L)
        if step <= 0 or n_kline <= step + 1:
            baselines[L] = 0.0
            continue
        total = 0.0
        cnt = 0
        # Entry matches event study semantics: signal on bar i -> entry close[i+1], exit close[i+1+L].
        for entry in range(1, n_kline - step):
            e_close = kline_closes[entry]
            x_close = kline_closes[entry + step]
            if (
                math.isfinite(e_close)
                and math.isfinite(x_close)
                and e_close > 0.0
                and x_close > 0.0
            ):
                r = (x_close - e_close) / e_close
                if math.isfinite(r):
                    total += r
                    cnt += 1
        avg = (total / cnt) if cnt > 0 else 0.0
        baselines[L] = avg if math.isfinite(avg) else 0.0
    return baselines


def _fast_evaluate_branch_events(
    rows_g: list[tuple[datetime, str, Any, float, float, float]],
    kline_dates: list[datetime],
    kline_closes: list[float],
    kline_vol_by_dt: dict[datetime, float],
    fwd_days: tuple[int, ...],
    min_net_ratio: float = 0.003,
    baseline_fwd: dict[int, float] | None = None,
) -> dict[str, Any]:
    n_kline = len(kline_dates)
    if not rows_g or n_kline == 0:
        return {"events": 0}
    if baseline_fwd is None:
        baseline_fwd = _compute_stock_baseline_forward_returns(kline_closes, fwd_days)
    returns: dict[int, list[float]] = {d: [] for d in fwd_days}
    event_count = 0
    for dt, _trader, _raw_p, buy_f, _sell_f, net_f in rows_g:
        if buy_f <= 0.0 or net_f <= 0.0:
            continue
        vol = kline_vol_by_dt.get(dt)
        if vol is not None and vol > 0.0 and net_f < vol * min_net_ratio:
            continue
        event_count += 1
        entry = bisect_right(kline_dates, dt)
        if entry >= n_kline:
            continue
        e_close = kline_closes[entry]
        if not math.isfinite(e_close) or e_close <= 0.0:
            continue
        for L in fwd_days:
            exit_ = entry + int(L)
            if exit_ >= n_kline:
                continue
            x_close = kline_closes[exit_]
            if not math.isfinite(x_close) or x_close <= 0.0:
                continue
            r = (x_close - e_close) / e_close
            if math.isfinite(r):
                returns[L].append(r)
    out: dict[str, Any] = {"events": event_count}
    for L in fwd_days:
        arr = returns[L]
        if arr:
            n_arr = len(arr)
            base_r = float(baseline_fwd.get(L, 0.0))
            if not math.isfinite(base_r):
                base_r = 0.0
            excess_arr = [x - base_r for x in arr]
            avg_ex = sum(excess_arr) / n_arr
            if not math.isfinite(avg_ex):
                avg_ex = sum(x / n_arr for x in excess_arr)
            edge = avg_ex * 100.0 if math.isfinite(avg_ex) else float("nan")
            win = sum(1 for x in excess_arr if x > 0.0) / n_arr
            out[f"edge_t{L}"] = round(edge, 3) if math.isfinite(edge) else None
            out[f"win_rate_t{L}"] = round(win * 100.0, 2)
            out[f"samples_t{L}"] = n_arr
        else:
            out[f"edge_t{L}"] = None
            out[f"win_rate_t{L}"] = None
            out[f"samples_t{L}"] = 0
    return out


def _fast_recent_activity(
    rows_g: list[tuple[datetime, str, Any, float, float, float]],
    as_of: date,
    recent_5_dates: set[datetime],
    recent_20_dates: set[datetime],
    kline_date_idx: dict[date, int] | None = None,
) -> dict[str, Any]:
    if not rows_g:
        return {}
    use_r5_set = bool(recent_5_dates)
    use_r20_set = bool(recent_20_dates)
    r5_cut = (
        None
        if use_r5_set
        else datetime.combine(
            as_of - timedelta(days=9) if as_of.toordinal() > 9 else date.min,
            datetime.min.time(),
        )
    )
    r20_cut = (
        None
        if use_r20_set
        else datetime.combine(
            as_of - timedelta(days=32) if as_of.toordinal() > 32 else date.min,
            datetime.min.time(),
        )
    )
    r5_sum = 0.0
    r20_sum = 0.0
    r5_buy_days = 0
    r5_sell_days = 0
    for dt, _trader, _raw_p, _buy_f, _sell_f, net_f in rows_g:
        if (dt in recent_5_dates) if use_r5_set else (dt > r5_cut):  # type: ignore[operator]
            r5_sum += net_f
            if net_f > 0.0:
                r5_buy_days += 1
            elif net_f < 0.0:
                r5_sell_days += 1
        if (dt in recent_20_dates) if use_r20_set else (dt > r20_cut):  # type: ignore[operator]
            r20_sum += net_f

    last_dt = rows_g[-1][0]
    last_net = rows_g[-1][5]
    # Anchor activity_streak to recent 5 sessions: if the branch has been inactive for
    # more than 5 trading days (or its latest row has zero net), do not report a stale streak.
    is_recent = (last_dt in recent_5_dates) if use_r5_set else (last_dt > r5_cut)  # type: ignore[operator]
    streak = 0
    streak_side = None
    if is_recent:
        prev_row_d: date | None = None
        for row in reversed(rows_g):
            cur_d = row[0].date()
            value = row[5]
            side = "buy" if value > 0.0 else "sell" if value < 0.0 else None
            if side is None:
                break
            if prev_row_d is not None:
                if kline_date_idx is not None:
                    i_prev = kline_date_idx.get(prev_row_d)
                    i_cur = kline_date_idx.get(cur_d)
                    if i_prev is not None and i_cur is not None and (i_prev - i_cur) > 2:
                        break
                elif (prev_row_d - cur_d).days > 5:
                    break
            if streak_side is None:
                streak_side = side
            if side != streak_side:
                break
            streak += 1
            prev_row_d = cur_d
    return {
        "recent_5d_net": int(round(r5_sum)) if math.isfinite(r5_sum) else 0,
        "recent_20d_net": int(round(r20_sum)) if math.isfinite(r20_sum) else 0,
        "recent_5d_buy_days": r5_buy_days,
        "recent_5d_sell_days": r5_sell_days,
        "latest_activity_date": str(last_dt.date()),
        "latest_net": int(round(last_net)) if math.isfinite(last_net) else 0,
        "activity_streak": streak,
        "activity_streak_side": streak_side,
    }


def _fast_branch_history(
    rows_g: list[tuple[datetime, str, Any, float, float, float]],
    limit: int = 60,
) -> list[dict[str, Any]]:
    if not rows_g:
        return []
    daily_buy: dict[datetime, float] = {}
    daily_sell: dict[datetime, float] = {}
    for dt, _trader, _raw_p, buy_f, sell_f, _net_f in rows_g:
        daily_buy[dt] = daily_buy.get(dt, 0.0) + buy_f
        daily_sell[dt] = daily_sell.get(dt, 0.0) + sell_f
    keep_n = max(5, int(limit))
    sorted_dts = sorted(daily_buy)[-keep_n:]
    out: list[dict[str, Any]] = []
    for dt in sorted_dts:
        b_v = daily_buy[dt]
        s_v = daily_sell[dt]
        n_v = b_v - s_v
        if not (math.isfinite(b_v) and math.isfinite(s_v) and math.isfinite(n_v)):
            continue
        out.append(
            {
                "date": str(dt.date()),
                "buy": int(round(b_v)),
                "sell": int(round(s_v)),
                "net": int(round(n_v)),
            }
        )
    return out


def analyze_stock_key_branches(
    db: Session,
    stock_id: str,
    as_of: Optional[date] = None,
    lookback_days: int = DEFAULT_LOOKBACK_DAYS,
    fwd_days: tuple[int, ...] = DEFAULT_FWD_DAYS,
    limit: int = 20,
    min_total_net_shares: int = 1,
    *,
    nature_cache: dict[str, str | None] | None = None,
    use_nature_cache: bool = True,
    prefetched_bars: list[dict[str, Any]] | None = None,
    prefetched_name: str | None = None,
) -> dict[str, Any]:
    """
    核心介面：對單一股票回測歷史分點，萃取「真正關鍵的分點」。
    """
    if as_of is None:
        date_rows = db.execute(
            text(
                """
                SELECT DISTINCT date FROM kline_technical
                WHERE stock_id = :sid
                  AND date IS NOT NULL
                  AND typeof(date) = 'text'
                  AND date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*'
                  AND open IS NOT NULL AND high IS NOT NULL AND low IS NOT NULL AND close IS NOT NULL
                  AND typeof(open) IN ('integer', 'real') AND typeof(high) IN ('integer', 'real')
                  AND typeof(low) IN ('integer', 'real') AND typeof(close) IN ('integer', 'real')
                  AND typeof(volume) IN ('integer', 'real')
                  AND open > 0 AND open < 9e999 AND high > 0 AND high < 9e999
                  AND low > 0 AND low < 9e999 AND close > 0 AND close < 9e999
                  AND volume IS NOT NULL AND volume > 0 AND volume < 9e999
                ORDER BY date DESC
                """
            ),
            {"sid": stock_id},
        ).fetchall()
        resolved_as_of: date | None = None
        for r in date_rows:
            if not r or r[0] is None or isinstance(r[0], (bytes, bytearray)):
                continue
            raw_d = str(r[0]).strip()[:10]
            if len(raw_d) != 10 or raw_d[4] != "-" or raw_d[7] != "-":
                continue
            if not (raw_d[:4].isdigit() and raw_d[5:7].isdigit() and raw_d[8:10].isdigit()):
                continue
            try:
                resolved_as_of = date.fromisoformat(raw_d)
                break
            except (TypeError, ValueError, OverflowError):
                continue
        as_of = resolved_as_of if resolved_as_of is not None else _taipei_today()
    else:
        as_of = _to_date(as_of)

    start = max(date.min, as_of - timedelta(days=lookback_days)) if as_of.toordinal() > lookback_days else date.min
    branch_groups, all_branch_dates, total_stock_activity = _load_stock_branch_groups(
        db, stock_id, start, as_of
    )
    # Point-in-time bound: never load K-lines after as_of (prevents lookahead bias).
    kline_dates, kline_closes, kline_vols, kline_vol_by_dt, kline_mid_by_dt = _load_kline_lookup(
        db, stock_id, start, as_of, prefetched_bars=prefetched_bars
    )

    if isinstance(prefetched_name, str) and prefetched_name != "":
        name = prefetched_name
    else:
        name_row = db.execute(
            text("SELECT name FROM stock_basic WHERE stock_id = :sid"), {"sid": stock_id}
        ).fetchone()
        name = name_row[0] if name_row else ""

    current_close: Optional[float] = None
    if kline_closes:
        cand = kline_closes[-1]
        if math.isfinite(cand) and cand > 0.0:
            current_close = cand

    if not branch_groups:
        return {
            "stock_id": stock_id,
            "name": name,
            "as_of": as_of.isoformat(),
            "lookback_days": lookback_days,
            "current_close": current_close,
            "branches_total": 0,
            "key_branch_count": 0,
            "next_day_flip_count": 0,
            "branches": [],
            "recent_buying": [],
            "recent_selling": [],
            "recent_battle": _build_recent_battle([], 0, 0),
            "note": "此股票在觀察區間內沒有分點資料；請先匯入／爬取歷史籌碼。",
        }

    if not math.isfinite(total_stock_activity) or total_stock_activity <= 0.0:
        total_stock_activity = 1.0
    total_stock_buy_activity = 0.0
    total_stock_sell_activity = 0.0
    for rows_g in branch_groups.values():
        for _dt, _trader, _raw_p, _buy_f, _sell_f, net_f in rows_g:
            if net_f > 0.0:
                total_stock_buy_activity += net_f
            elif net_f < 0.0:
                total_stock_sell_activity += -net_f
    if not math.isfinite(total_stock_buy_activity) or total_stock_buy_activity <= 0.0:
        total_stock_buy_activity = total_stock_activity
    if not math.isfinite(total_stock_sell_activity) or total_stock_sell_activity <= 0.0:
        total_stock_sell_activity = total_stock_activity

    recent_delta = int(round(RECENT_WINDOW_DAYS * 1.6))
    recent_cutoff_d = as_of - timedelta(days=recent_delta) if as_of.toordinal() > recent_delta else date.min
    recent_cutoff_dt = datetime(recent_cutoff_d.year, recent_cutoff_d.month, recent_cutoff_d.day)
    recent_5_dates = set(kline_dates[-5:])
    recent_20_dates = set(kline_dates[-20:])
    kline_date_idx = {dt.date(): idx for idx, dt in enumerate(kline_dates)} if kline_dates else None
    baseline_fwd = _compute_stock_baseline_forward_returns(kline_closes, fwd_days)
    market_volume_5d = float(sum(kline_vols[-5:])) if kline_vols else 0.0
    if not math.isfinite(market_volume_5d) or market_volume_5d < 0.0:
        market_volume_5d = 0.0
    branch_coverage_5d = len(all_branch_dates & recent_5_dates) if recent_5_dates else 0

    local_nature_cache: dict[str, str | None] | None = (
        (nature_cache if nature_cache is not None else dict(load_branch_nature_cache(db)))
        if use_nature_cache
        else None
    )

    results: list[dict[str, Any]] = []
    rows_by_entry_idx: list[list[tuple[datetime, str, Any, float, float, float]]] = []
    for tid, rows_g in branch_groups.items():
        n_rows = len(rows_g)
        if n_rows > 1:
            is_sorted = True
            prev_dt = rows_g[0][0]
            for idx_r in range(1, n_rows):
                cur_dt = rows_g[idx_r][0]
                if cur_dt < prev_dt:
                    is_sorted = False
                    break
                prev_dt = cur_dt
            if not is_sorted:
                rows_g.sort(key=lambda item: item[0])

        total_net = 0.0
        recent_net = 0.0
        buy_side_net = 0.0
        sell_side_net = 0.0
        for dt, _trader, _raw_p, _buy_f, _sell_f, net_f in rows_g:
            total_net += net_f
            if dt > recent_cutoff_dt:
                recent_net += net_f
            if net_f > 0.0:
                buy_side_net += net_f
            elif net_f < 0.0:
                sell_side_net += -net_f
        activity = _fast_recent_activity(
            rows_g, as_of, recent_5_dates, recent_20_dates, kline_date_idx=kline_date_idx
        )
        recent_5d_net_val = abs(int(activity.get("recent_5d_net") or 0))
        # Retain active 5d buyers/sellers even if 180d cumulative total_net nets near zero
        # (e.g. a branch that accumulated earlier and just finished dumping this week).
        if not math.isfinite(total_net) or (
            abs(total_net) < min_total_net_shares and recent_5d_net_val < min_total_net_shares
        ):
            continue
        if not math.isfinite(recent_net):
            recent_net = 0.0
        if not math.isfinite(buy_side_net):
            buy_side_net = 0.0
        if not math.isfinite(sell_side_net):
            sell_side_net = 0.0

        trader = rows_g[-1][1] or ""
        if total_net >= 0.0:
            side_activity = buy_side_net
            side_denom = total_stock_buy_activity
        else:
            side_activity = sell_side_net
            side_denom = total_stock_sell_activity
        share_conc = side_activity / side_denom if side_denom > 0.0 else 0.0
        if not math.isfinite(share_conc):
            share_conc = 0.0

        flip_rate, flip_samples = _fast_overnight_flip_rate(rows_g, kline_date_idx=kline_date_idx)
        vwap = _fast_branch_vwap(rows_g, kline_mid_by_dt)
        near_cost = None
        if vwap and current_close:
            deviation = abs(current_close - vwap) / vwap
            if math.isfinite(deviation):
                near_cost = max(0.0, 1.0 - deviation)

        stats = _fast_evaluate_branch_events(
            rows_g,
            kline_dates,
            kline_closes,
            kline_vol_by_dt,
            fwd_days=fwd_days,
            baseline_fwd=baseline_fwd,
        )

        nature = classify_branch_from_history(
            db,
            str(tid),
            lookback_days=90,
            persist=False,
            nature_cache=local_nature_cache,
            trader_name=trader,
            as_of=as_of,
            use_nature_cache=use_nature_cache,
        )
        behavior = nature or "retail"
        if nature != "foreign":
            if (flip_rate or 0.0) >= OVERNIGHT_FLIP_STRONG:
                behavior = "next_day"
            elif (
                int(stats.get("events") or 0) >= MIN_BRANCH_EVENTS
                and int(activity.get("recent_20d_net") or 0) > 0
                and (flip_rate is None or flip_rate < OVERNIGHT_FLIP_MODERATE)
            ):
                behavior = "swing"

        entry = {
            "securities_trader_id": str(tid),
            "securities_trader": trader,
            "total_net": int(round(total_net)),
            "recent_net": int(round(recent_net)) if math.isfinite(recent_net) else 0,
            "buy_side_net": int(round(buy_side_net)),
            "sell_side_net": int(round(sell_side_net)),
            "top3_conc": round(share_conc, 4),
            "events": stats.get("events", 0),
            "edge_t5": stats.get("edge_t5"),
            "edge_t10": stats.get("edge_t10"),
            "win_rate_t5": stats.get("win_rate_t5"),
            "win_rate_t10": stats.get("win_rate_t10"),
            "samples_t5": stats.get("samples_t5"),
            "samples_t10": stats.get("samples_t10"),
            "overnight_flip_rate": round(flip_rate, 4) if flip_rate is not None else None,
            "overnight_flip_samples": flip_samples,
            "branch_vwap": round(vwap, 2) if vwap else None,
            "near_cost_score": round(near_cost, 4) if near_cost is not None else None,
            "nature_tag": behavior,
            "history": [],
            **activity,
        }

        score_stats = dict(entry)
        score_stats["recent_net"] = recent_net
        score_stats["total_net"] = total_net
        score_stats["top3_conc"] = share_conc
        score_stats["near_cost_score"] = near_cost

        key_score, reasons = _compose_key_score(score_stats)
        entry["key_score"] = key_score
        entry["battle_quality_score"] = score_stats.get("battle_quality_score", 40.0)
        entry["confidence_score"] = round(min(100.0, float(entry["events"]) / 12.0 * 100.0), 1)
        entry["reasons"] = reasons
        entry["is_key"] = (
            key_score >= 65
            and entry["events"] >= MIN_BRANCH_EVENTS
            and entry["confidence_score"] >= 55
        )

        results.append(entry)
        rows_by_entry_idx.append(rows_g)

    rows_by_id = {id(entry): rows_g for entry, rows_g in zip(results, rows_by_entry_idx)}
    results.sort(
        key=lambda r: (
            r["key_score"],
            -999.0 if r.get("edge_t10") is None else float(r["edge_t10"]),
            r.get("events") or 0,
        ),
        reverse=True,
    )

    key_count = sum(1 for r in results if r["is_key"])
    flip_count = sum(
        1
        for r in results
        if (r.get("overnight_flip_rate") or 0) >= OVERNIGHT_FLIP_STRONG
    )
    recent_battle = _build_recent_battle(results, market_volume_5d, branch_coverage_5d)
    recent_buying = sorted(
        (row for row in results if int(row.get("recent_5d_net") or 0) > 0),
        key=lambda row: (float(row.get("strength_score") or 0), int(row.get("recent_5d_net") or 0)),
        reverse=True,
    )[:5]
    recent_selling = sorted(
        (row for row in results if int(row.get("recent_5d_net") or 0) < 0),
        key=lambda row: (float(row.get("strength_score") or 0), abs(int(row.get("recent_5d_net") or 0))),
        reverse=True,
    )[:5]

    top_branches = results[:limit]
    populated_ids: set[int] = set()
    for entry in (*top_branches, *recent_buying, *recent_selling):
        eid = id(entry)
        if eid in populated_ids:
            continue
        populated_ids.add(eid)
        entry["history"] = _fast_branch_history(rows_by_id[eid], limit=60)

    return {
        "stock_id": stock_id,
        "name": name,
        "as_of": as_of.isoformat(),
        "lookback_days": lookback_days,
        "fwd_days": list(fwd_days),
        "current_close": current_close,
        "branches_total": len(results),
        "key_branch_count": key_count,
        "next_day_flip_count": flip_count,
        "recent_buying": recent_buying,
        "recent_selling": recent_selling,
        "recent_battle": recent_battle,
        "branches": top_branches,
        "note": (
            f"資料區間 {start.isoformat()} ~ {as_of.isoformat()}；"
            f"共 {len(results)} 家分點 / 核心 {key_count} 家 / 隔日沖 {flip_count} 家。"
        ),
    }


def history_coverage(
    db: Session,
    stock_id: str,
    lookback_days: int = DEFAULT_LOOKBACK_DAYS,
    as_of: Optional[date] = None,
) -> dict[str, Any]:
    """查該股在 daily_chip 的實際天數覆蓋，供前端提示是否要補抓歷史。"""
    if as_of is None:
        today = _taipei_today()
        start = today - timedelta(days=lookback_days)
        row = db.execute(
            text(
                """
                SELECT MIN(date), MAX(date), COUNT(DISTINCT date)
                FROM daily_chip
                WHERE stock_id = :sid AND date >= :sd
                """
            ),
            {"sid": stock_id, "sd": start.isoformat()},
        ).fetchone()
    else:
        ref_date = _to_date(as_of)
        start = (
            ref_date - timedelta(days=lookback_days)
            if ref_date.toordinal() > lookback_days
            else date.min
        )
        row = db.execute(
            text(
                """
                SELECT MIN(date), MAX(date), COUNT(DISTINCT date)
                FROM daily_chip
                WHERE stock_id = :sid AND date >= :sd AND date <= :ed
                """
            ),
            {"sid": stock_id, "sd": start.isoformat(), "ed": ref_date.isoformat()},
        ).fetchone()
    if not row or not row[0]:
        return {
            "stock_id": stock_id,
            "days": 0,
            "first": None,
            "last": None,
            "lookback_days": lookback_days,
        }
    return {
        "stock_id": stock_id,
        "days": int(row[2] or 0),
        "first": str(row[0]) if row[0] else None,
        "last": str(row[1]) if row[1] else None,
        "lookback_days": lookback_days,
    }


def _latest_kline_snapshot(db: Session, stock_id: str, as_of: date | None = None) -> dict[str, Any] | None:
    params: dict[str, Any] = {"sid": stock_id}
    where_as_of = ""
    if as_of is not None:
        where_as_of = " AND date <= :as_of "
        params["as_of"] = _to_date(as_of).isoformat()
    row = db.execute(
        text(
            f"""
            SELECT date, open, high, low, close, volume, ma20
            FROM kline_technical
            WHERE stock_id=:sid {where_as_of}
              AND open IS NOT NULL AND high IS NOT NULL AND low IS NOT NULL AND close IS NOT NULL
              AND open > 0 AND high > 0 AND low > 0 AND close > 0
              AND volume IS NOT NULL AND volume > 0
            ORDER BY date DESC
            LIMIT 1
            """
        ),
        params,
    ).fetchone()
    if not row:
        return None
    d, o, h, l, c, v, ma20 = row
    d_obj = _to_date(d)
    prev = db.execute(
        text(
            """
            SELECT close
            FROM kline_technical
            WHERE stock_id=:sid AND date < :d
              AND close IS NOT NULL AND close > 0
              AND volume IS NOT NULL AND volume > 0
            ORDER BY date DESC
            LIMIT 1
            """
        ),
        {"sid": stock_id, "d": d_obj.isoformat()},
    ).fetchone()
    prev_close = float(prev[0]) if prev and prev[0] else None
    day_chg_pct = None
    if prev_close and prev_close > 0:
        day_chg_pct = (float(c) - prev_close) / prev_close * 100.0
    return {
        "date": d_obj,
        "open": float(o),
        "high": float(h),
        "low": float(l),
        "close": float(c),
        "volume": int(v or 0),
        "ma20": float(ma20) if ma20 is not None else None,
        "prev_close": prev_close,
        "day_chg_pct": day_chg_pct,
    }


def scan_watchlist_build_candidates(
    db: Session,
    stock_ids: list[str],
    as_of: date | None = None,
    lookback_days: int = DEFAULT_LOOKBACK_DAYS,
    limit: int = 30,
    strategy_decisions: dict[str, dict[str, Any]] | None = None,
    *,
    valuation_map: dict[str, dict[str, Any]] | None = None,
    use_nature_cache: bool = True,
) -> dict[str, Any]:
    """自選股快速建倉掃描。

    v2 用估值、價格位置、法人/ETF 與關鍵分點共同評分；分點歷史不足
    時會明確標記，而不是把整檔股票排除，讓靜態版自選股也可使用。
    """
    cleaned = [str(x).strip() for x in stock_ids if str(x).strip()]
    cleaned = list(dict.fromkeys(cleaned))
    if not cleaned:
        return {"as_of": str(as_of or _taipei_today()), "count": 0, "items": []}
    extra_kwargs: dict[str, Any] = {}
    if valuation_map is not None:
        extra_kwargs["valuation_map"] = valuation_map
    if not use_nature_cache:
        extra_kwargs["use_nature_cache"] = False
    return build_entry_signals(
        db,
        stock_ids=cleaned,
        as_of=as_of,
        limit=limit,
        strategy_decisions=strategy_decisions,
        **extra_kwargs,
    )
