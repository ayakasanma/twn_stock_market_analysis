"""Point-in-time, cost-aware strategy research and decision snapshots.

The production site is static, so this module computes one market-wide snapshot
inside GitHub Actions and stores only compact aggregates/current decisions. Raw
trades stay in memory and are never exported as one file per stock or strategy.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
import json
import math
from typing import Any, Iterable

import numpy as np
import pandas as pd
from sqlalchemy import inspect as sa_inspect, text
from sqlalchemy.orm import Session

from backend.services.screening_bulk import (
    bulk_branch_nets,
    bulk_custodian_change,
    bulk_custodian_structure,
    bulk_trust_metrics,
)


MODEL_VERSION = "warrant-brother-open-data-v3"
HORIZONS = (1, 3, 5, 10, 20)
BUY_COMMISSION_PCT = 0.1425
SELL_COMMISSION_PCT = 0.1425
SELL_TAX_PCT = 0.3
SLIPPAGE_BPS_PER_SIDE = 10.0
ROUND_TRIP_COST_PCT = BUY_COMMISSION_PCT + SELL_COMMISSION_PCT + SELL_TAX_PCT


@dataclass(frozen=True)
class StrategyDefinition:
    id: str
    family: str
    label: str
    direction: str
    optimized: bool
    primary_horizon: int
    stop_pct: float
    target_pct: float
    cooldown_days: int
    description: str
    source_urls: tuple[str, ...]


SOURCES = {
    "pocket": "https://smart.businessweekly.com.tw/Books/detail2.aspx?id=56668",
    "main_trust": "https://smart.businessweekly.com.tw/Reading/WebArticle.aspx?id=7007906",
    "branch": "https://smarttest.businessweekly.com.tw/Magazine/detail.aspx?id=7009257&p=2",
    "system": "https://cmnews.com.tw/article/warrant-cdafbd70-2dc3-11e9-a56c-93c5cf94907d",
    "bollinger": "https://cmnews.com.tw/article/warrant-d16cbc5c-d95b-11ef-96a0-4b37c3f816e1",
    "floor": "https://smart.businessweekly.com.tw/Books/detail2.aspx?id=56667",
    "regime": "https://cmnews.com.tw/article/warrant-de016f70-2e68-11e4-a624-111e92b86ae7",
}

COST_SOURCES = {
    "commission": "https://www.twse.com.tw/zh/about/company/guide.html",
    "transaction_tax": "https://www.etax.nat.gov.tw/etwmain/tax-info/understanding/tax-knowledge/rwG2M1N",
}

VALIDATION_SOURCES = {
    "backtest_overfitting": "https://escholarship.org/uc/item/4hn4t174",
}


STRATEGIES: tuple[StrategyDefinition, ...] = (
    StrategyDefinition(
        "breakout_base", "breakout", "量價突破公開規則基線", "long", False, 10, 6.0, 12.0, 10,
        "60 日壓力突破、量能放大且月線向上；只使用當日收盤前可取得資訊。",
        (SOURCES["pocket"], SOURCES["system"]),
    ),
    StrategyDefinition(
        "breakout_no_chase", "breakout", "量價突破＋禁追優化", "long", True, 10, 5.5, 11.0, 10,
        "在突破基線上限制單日漲幅、月線乖離與空頭盤勢，檢驗避免追高是否增加淨期望值。",
        (SOURCES["system"], SOURCES["regime"]),
    ),
    StrategyDefinition(
        "boll_squeeze_base", "boll_squeeze", "布林窄帶突破基線", "long", False, 10, 5.0, 10.0, 10,
        "前一日布林帶寬低於 5%，當日收盤突破上軌且月線日斜率至少 0.4%。",
        (SOURCES["bollinger"],),
    ),
    StrategyDefinition(
        "boll_squeeze_confirmed", "boll_squeeze", "布林窄帶＋量價確認", "long", True, 10, 5.0, 10.0, 10,
        "窄帶突破再要求適度量增、非空頭盤勢與不超過前三根的追價風險限制。",
        (SOURCES["bollinger"], SOURCES["system"]),
    ),
    StrategyDefinition(
        "ma20_pullback_base", "ma20_pullback", "月線拉回基線", "long", False, 10, 5.0, 8.0, 8,
        "多頭排列後回到 20MA 附近且量縮，模擬等拉回而非追價。",
        (SOURCES["system"],),
    ),
    StrategyDefinition(
        "ma20_pullback_confirmed", "ma20_pullback", "月線拉回＋續強確認", "long", True, 10, 4.5, 8.0, 8,
        "月線拉回加上中期動能、非空頭盤勢與非重挫條件。",
        (SOURCES["system"], SOURCES["regime"]),
    ),
    StrategyDefinition(
        "floor_reversal_base", "floor_reversal", "地板股二倍量基線", "long", False, 5, 5.0, 6.0, 6,
        "股價落入自身一年負乖離尾端、黑 K 且成交量超過 20 日均量兩倍。",
        (SOURCES["floor"],),
    ),
    StrategyDefinition(
        "floor_reversal_regime", "floor_reversal", "地板股＋弱勢盤優化", "long", True, 5, 4.5, 6.0, 6,
        "地板股基線僅在盤整／空頭採用，並排除仍在加速破底的標的。",
        (SOURCES["floor"], SOURCES["regime"]),
    ),
    StrategyDefinition(
        "distribution_warning_base", "distribution_warning", "高檔量價轉弱警示", "avoid", False, 5, 0.0, 0.0, 5,
        "短線漲多後出現爆量黑 K，評估未來下跌率；這是避開訊號，不是假設可放空。",
        (SOURCES["branch"], SOURCES["main_trust"]),
    ),
    StrategyDefinition(
        "distribution_warning_confirmed", "distribution_warning", "高檔轉弱＋盤勢確認", "avoid", True, 5, 0.0, 0.0, 5,
        "高檔量價轉弱再要求跌破 5MA 或非多頭盤勢，降低過早警示。",
        (SOURCES["branch"], SOURCES["regime"]),
    ),
)


def _finite(value: Any, digits: int = 4) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return round(number, digits) if math.isfinite(number) else None


def _json_ready(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _json_ready(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_ready(v) for v in value]
    if isinstance(value, (np.bool_,)):
        return bool(value)
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.floating, float)):
        return _finite(value)
    if isinstance(value, (pd.Timestamp, datetime, date)):
        return str(value)[:10]
    if value is None:
        return None
    if not isinstance(value, (str, bytes, bool)):
        try:
            missing = pd.isna(value)
            if isinstance(missing, (bool, np.bool_)) and bool(missing):
                return None
        except (TypeError, ValueError):
            pass
    return value


def _rolling(grouped: Any, column: str, window: int, min_periods: int | None = None, op: str = "mean") -> pd.Series:
    minimum = min_periods if min_periods is not None else window
    return grouped[column].transform(lambda series: getattr(series.rolling(window, min_periods=minimum), op)())


def build_kline_features(raw: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Build trailing-only features and market regimes from OHLCV rows."""
    required = {"stock_id", "date", "open", "high", "low", "close", "volume"}
    missing = required - set(raw.columns)
    if missing:
        raise ValueError(f"missing kline columns: {sorted(missing)}")
    df = raw.copy()
    df["stock_id"] = df["stock_id"].astype(str)
    df["date"] = pd.to_datetime(df["date"])
    for column in ["open", "high", "low", "close", "volume"]:
        df[column] = pd.to_numeric(df[column], errors="coerce")
    df = df.dropna(subset=["date", "open", "high", "low", "close", "volume"]).sort_values(["stock_id", "date"])
    df = df[(df[["open", "high", "low", "close"]] > 0).all(axis=1) & (df["volume"] > 0)]
    grouped = df.groupby("stock_id", group_keys=False)

    df["prev_close"] = grouped["close"].shift(1)
    df["day_return_pct"] = (df["close"] / df["prev_close"] - 1.0) * 100.0
    df["ma5"] = _rolling(grouped, "close", 5)
    df["ma20"] = _rolling(grouped, "close", 20)
    df["ma60"] = _rolling(grouped, "close", 60)
    previous_ma20 = df.groupby("stock_id")["ma20"].shift(1)
    df["ma20_slope_pct"] = (df["ma20"] / previous_ma20 - 1.0) * 100.0
    df["ma20_gap_pct"] = (df["close"] / df["ma20"] - 1.0) * 100.0
    df["ret5_pct"] = (df["close"] / grouped["close"].shift(5) - 1.0) * 100.0
    df["ret20_pct"] = (df["close"] / grouped["close"].shift(20) - 1.0) * 100.0
    df["ret60_pct"] = (df["close"] / grouped["close"].shift(60) - 1.0) * 100.0
    df["prior20_high"] = grouped["high"].transform(lambda s: s.shift(1).rolling(20, min_periods=20).max())
    df["prior60_high"] = grouped["high"].transform(lambda s: s.shift(1).rolling(60, min_periods=60).max())
    df["prior20_low"] = grouped["low"].transform(lambda s: s.shift(1).rolling(20, min_periods=20).min())
    df["avg20_volume"] = grouped["volume"].transform(lambda s: s.shift(1).rolling(20, min_periods=15).mean())
    df["volume_ratio"] = df["volume"] / df["avg20_volume"].replace(0, np.nan)
    std20 = _rolling(grouped, "close", 20, op="std")
    df["boll_upper"] = df["ma20"] + std20 * 2.0
    df["boll_lower"] = df["ma20"] - std20 * 2.0
    df["boll_width_pct"] = (df["boll_upper"] - df["boll_lower"]) / df["ma20"] * 100.0
    df["prev_boll_width_pct"] = df.groupby("stock_id")["boll_width_pct"].shift(1)
    previous_close = grouped["close"].shift(1)
    true_range = pd.concat(
        [
            (df["high"] - df["low"]).abs(),
            (df["high"] - previous_close).abs(),
            (df["low"] - previous_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    df["atr14"] = true_range.groupby(df["stock_id"]).transform(lambda s: s.rolling(14, min_periods=10).mean())
    df["volatility20"] = df["day_return_pct"].groupby(df["stock_id"]).transform(
        lambda s: s.rolling(20, min_periods=15).std()
    )
    df["ma_gap_q10"] = df["ma20_gap_pct"].groupby(df["stock_id"]).transform(
        lambda s: s.shift(1).rolling(252, min_periods=120).quantile(0.10)
    )

    market = (
        df.dropna(subset=["ma20", "ret20_pct"])
        .groupby("date")
        .agg(
            breadth_above_ma20=("ma20_gap_pct", lambda s: float((s > 0).mean())),
            median_return_20d=("ret20_pct", "median"),
            median_volatility_20d=("volatility20", "median"),
            stock_count=("stock_id", "nunique"),
        )
        .reset_index()
        .sort_values("date")
    )
    market["trailing_vol_median"] = market["median_volatility_20d"].rolling(252, min_periods=60).median()
    market["trend_regime"] = np.select(
        [
            (market["breadth_above_ma20"] >= 0.60) & (market["median_return_20d"] > 0),
            (market["breadth_above_ma20"] <= 0.40) & (market["median_return_20d"] < 0),
        ],
        ["bull", "bear"],
        default="range",
    )
    market["vol_regime"] = np.where(
        market["trailing_vol_median"].notna()
        & (market["median_volatility_20d"] > market["trailing_vol_median"]),
        "high_vol",
        "normal_vol",
    )
    market["regime"] = market["trend_regime"] + "_" + market["vol_regime"]
    df = df.merge(market[["date", "regime", "trend_regime", "breadth_above_ma20"]], on="date", how="left")
    return df, market


def strategy_masks(features: pd.DataFrame) -> dict[str, pd.Series]:
    """Return source and optimized variants without using future observations."""
    liquid = features["volume"].fillna(0) >= 500
    breakout = (
        liquid
        & (features["close"] >= features["prior60_high"] * 0.995)
        & (features["volume_ratio"] >= 1.20)
        & (features["ma20_slope_pct"] > 0)
        & (features["close"] > features["ma20"])
    )
    boll = (
        liquid
        & (features["prev_boll_width_pct"] < 5.0)
        & (features["close"] > features["boll_upper"])
        & (features["ma20_slope_pct"] >= 0.40)
    )
    pullback = (
        liquid
        & (features["ma20"] > features["ma60"])
        & (features["ma20_slope_pct"] > 0)
        & features["ma20_gap_pct"].between(-2.0, 3.0)
        & (features["volume_ratio"] <= 1.20)
        & (features["ret20_pct"] > 3.0)
    )
    floor = (
        liquid
        & (features["ma_gap_q10"].notna())
        & (features["ma20_gap_pct"] <= features["ma_gap_q10"])
        & (features["volume_ratio"] >= 2.0)
        & (features["day_return_pct"] < 0)
    )
    distribution = (
        liquid
        & (features["ret5_pct"] >= 10.0)
        & (features["volume_ratio"] >= 1.50)
        & (features["close"] < features["open"])
    )
    return {
        "breakout_base": breakout,
        "breakout_no_chase": breakout
        & features["day_return_pct"].between(0.0, 5.0)
        & (features["ma20_gap_pct"] <= 10.0)
        & (features["trend_regime"] != "bear"),
        "boll_squeeze_base": boll,
        "boll_squeeze_confirmed": boll
        & features["volume_ratio"].between(1.10, 3.0)
        & (features["day_return_pct"] <= 5.0)
        & (features["trend_regime"] != "bear"),
        "ma20_pullback_base": pullback,
        "ma20_pullback_confirmed": pullback
        & features["volume_ratio"].between(0.40, 1.0)
        & (features["day_return_pct"] > -4.0)
        & (features["trend_regime"] != "bear"),
        "floor_reversal_base": floor,
        "floor_reversal_regime": floor
        & (features["trend_regime"].isin(["bear", "range"]))
        & (features["close"] > features["prior20_low"] * 0.92),
        "distribution_warning_base": distribution,
        "distribution_warning_confirmed": distribution
        & ((features["close"] < features["ma5"]) | (features["trend_regime"] != "bull")),
    }


def _net_long_return(entry_open: float, exit_price: float) -> float:
    slippage = SLIPPAGE_BPS_PER_SIDE / 10000.0
    effective_entry = entry_open * (1.0 + slippage)
    effective_exit = exit_price * (1.0 - slippage)
    return (effective_exit / effective_entry - 1.0) * 100.0 - ROUND_TRIP_COST_PCT


def _managed_exit(
    bars: pd.DataFrame,
    entry_open: float,
    definition: StrategyDefinition,
) -> tuple[float, str, str, float, float]:
    """Conservative stop/target/trailing simulation for one long trade."""
    stop = entry_open * (1.0 - definition.stop_pct / 100.0)
    target = entry_open * (1.0 + definition.target_pct / 100.0)
    peak = entry_open
    exit_price = float(bars.iloc[-1]["close"])
    exit_date = str(pd.Timestamp(bars.iloc[-1]["date"]).date())
    reason = "time_stop"
    highs: list[float] = []
    lows: list[float] = []
    for _, bar in bars.iterrows():
        open_ = float(bar["open"])
        high = float(bar["high"])
        low = float(bar["low"])
        highs.append(high)
        lows.append(low)
        if open_ <= stop:
            exit_price, reason = open_, "gap_stop"
            exit_date = str(pd.Timestamp(bar["date"]).date())
            break
        # If both levels occur in one daily candle, assume the stop happened first.
        if low <= stop and high >= target:
            exit_price, reason = stop, "stop_first_same_bar"
            exit_date = str(pd.Timestamp(bar["date"]).date())
            break
        if low <= stop:
            exit_price, reason = stop, "risk_stop"
            exit_date = str(pd.Timestamp(bar["date"]).date())
            break
        if high >= target:
            exit_price, reason = target, "target"
            exit_date = str(pd.Timestamp(bar["date"]).date())
            break
        peak = max(peak, high)
        if peak >= entry_open * 1.05:
            trailing = peak * 0.93
            stop = max(stop, trailing)
            if low <= stop:
                exit_price, reason = stop, "trailing_stop"
                exit_date = str(pd.Timestamp(bar["date"]).date())
                break
    mfe = (max(highs) / entry_open - 1.0) * 100.0 if highs else 0.0
    mae = (min(lows) / entry_open - 1.0) * 100.0 if lows else 0.0
    return exit_price, exit_date, reason, mfe, mae


def _dedupe_indices(indices: Iterable[int], cooldown: int) -> list[int]:
    selected: list[int] = []
    last = -10_000
    for idx in indices:
        if idx - last > cooldown:
            selected.append(int(idx))
            last = int(idx)
    return selected


def evaluate_strategy_records(features: pd.DataFrame) -> tuple[pd.DataFrame, dict[str, int]]:
    masks = strategy_masks(features)
    definition_map = {definition.id: definition for definition in STRATEGIES}
    records: list[dict[str, Any]] = []
    skipped = {"insufficient_future": 0, "invalid_entry": 0, "limit_locked": 0}
    for stock_id, original in features.groupby("stock_id", sort=False):
        original = original.sort_values("date")
        group = original.reset_index(drop=True)
        for strategy_id, definition in definition_map.items():
            # The global mask retains the feature frame's original row indices.
            signal_positions = np.flatnonzero(
                masks[strategy_id].loc[original.index].fillna(False).to_numpy()
            )
            for signal_idx in _dedupe_indices(signal_positions, definition.cooldown_days):
                entry_idx = signal_idx + 1
                max_horizon = max(HORIZONS)
                if entry_idx >= len(group) or signal_idx + max_horizon >= len(group):
                    skipped["insufficient_future"] += 1
                    continue
                entry_bar = group.iloc[entry_idx]
                entry_open = _finite(entry_bar["open"], 8)
                if entry_open is None or entry_open <= 0 or float(entry_bar["volume"] or 0) <= 0:
                    skipped["invalid_entry"] += 1
                    continue
                previous_close = float(group.iloc[signal_idx]["close"])
                if (
                    definition.direction == "long"
                    and entry_open >= previous_close * 1.095
                    and float(entry_bar["high"]) == float(entry_bar["low"])
                ):
                    skipped["limit_locked"] += 1
                    continue
                horizon_returns: dict[str, float] = {}
                for horizon in HORIZONS:
                    exit_close = float(group.iloc[signal_idx + horizon]["close"])
                    long_return = _net_long_return(entry_open, exit_close)
                    horizon_returns[f"return_{horizon}d_pct"] = (
                        -((exit_close / entry_open - 1.0) * 100.0)
                        if definition.direction == "avoid"
                        else long_return
                    )
                primary_bars = group.iloc[entry_idx : signal_idx + definition.primary_horizon + 1]
                if definition.direction == "avoid":
                    forward_return = (float(primary_bars.iloc[-1]["close"]) / entry_open - 1.0) * 100.0
                    managed_return = -forward_return
                    exit_date = str(pd.Timestamp(primary_bars.iloc[-1]["date"]).date())
                    exit_reason = "avoidance_horizon"
                    mfe = (primary_bars["high"].max() / entry_open - 1.0) * 100.0
                    mae = (primary_bars["low"].min() / entry_open - 1.0) * 100.0
                else:
                    exit_price, exit_date, exit_reason, mfe, mae = _managed_exit(primary_bars, entry_open, definition)
                    managed_return = _net_long_return(entry_open, exit_price)
                signal_row = group.iloc[signal_idx]
                records.append(
                    {
                        "strategy_id": strategy_id,
                        "family": definition.family,
                        "optimized": definition.optimized,
                        "direction": definition.direction,
                        "stock_id": str(stock_id),
                        "signal_date": str(pd.Timestamp(signal_row["date"]).date()),
                        "entry_date": str(pd.Timestamp(entry_bar["date"]).date()),
                        "exit_date": exit_date,
                        "year": int(pd.Timestamp(signal_row["date"]).year),
                        "regime": str(signal_row.get("regime") or "unknown"),
                        "return_pct": managed_return,
                        "mfe_pct": mfe,
                        "mae_pct": mae,
                        "exit_reason": exit_reason,
                        **horizon_returns,
                    }
                )
    return pd.DataFrame(records), skipped


def wilson_interval(wins: int, total: int, z: float = 1.96) -> tuple[float | None, float | None]:
    if total <= 0:
        return None, None
    p = wins / total
    denominator = 1.0 + z * z / total
    centre = p + z * z / (2.0 * total)
    spread = z * math.sqrt((p * (1.0 - p) + z * z / (4.0 * total)) / total)
    return (centre - spread) / denominator, (centre + spread) / denominator


def summarize_trades(trades: pd.DataFrame, return_column: str = "return_pct") -> dict[str, Any]:
    if trades.empty or return_column not in trades:
        return {
            "sample_count": 0,
            "status": "insufficient",
            "win_rate_pct": None,
            "win_rate_ci95": [None, None],
            "avg_return_pct": None,
            "median_return_pct": None,
            "profit_factor": None,
            "max_drawdown_pct": None,
            "avg_mfe_pct": None,
            "avg_mae_pct": None,
            "stability_grade": "insufficient",
        }
    returns = pd.to_numeric(trades[return_column], errors="coerce").dropna()
    if returns.empty:
        return summarize_trades(pd.DataFrame())
    wins = int((returns > 0).sum())
    lower, upper = wilson_interval(wins, len(returns))
    positive_sum = float(returns[returns > 0].sum())
    negative_sum = abs(float(returns[returns < 0].sum()))
    daily = (
        trades.assign(_return=pd.to_numeric(trades[return_column], errors="coerce"))
        .dropna(subset=["_return"])
        .groupby("exit_date")["_return"]
        .mean()
        .sort_index()
    )
    equity = (1.0 + daily / 100.0).cumprod()
    drawdown = (equity / equity.cummax() - 1.0) * 100.0
    years = (
        trades.assign(_return=pd.to_numeric(trades[return_column], errors="coerce"))
        .groupby("year")["_return"]
        .agg(["count", "mean"])
    )
    positive_years = int((years["mean"] > 0).sum())
    years_tested = int(len(years))
    profit_factor = positive_sum / negative_sum if negative_sum > 0 else None
    avg_return = float(returns.mean())
    if len(returns) >= 100 and years_tested >= 3 and avg_return > 0 and (profit_factor or 0) >= 1.15 and positive_years / years_tested >= 0.60:
        grade = "A"
    elif len(returns) >= 50 and years_tested >= 2 and avg_return > 0 and (profit_factor or 0) >= 1.0:
        grade = "B"
    elif len(returns) >= 20:
        grade = "C"
    else:
        grade = "insufficient"
    return {
        "sample_count": int(len(returns)),
        "status": "ready" if len(returns) >= 30 else "insufficient",
        "win_count": wins,
        "win_rate_pct": _finite(wins / len(returns) * 100.0, 2),
        "win_rate_ci95": [_finite(lower * 100.0 if lower is not None else None, 2), _finite(upper * 100.0 if upper is not None else None, 2)],
        "avg_return_pct": _finite(avg_return, 3),
        "median_return_pct": _finite(returns.median(), 3),
        "p10_return_pct": _finite(returns.quantile(0.10), 3),
        "worst_return_pct": _finite(returns.min(), 3),
        "profit_factor": _finite(profit_factor, 3),
        "max_drawdown_pct": _finite(drawdown.min() if len(drawdown) else None, 3),
        "max_drawdown_method": "equal_weight_exit_cohort_curve",
        "avg_mfe_pct": _finite(pd.to_numeric(trades.get("mfe_pct"), errors="coerce").mean(), 3),
        "avg_mae_pct": _finite(pd.to_numeric(trades.get("mae_pct"), errors="coerce").mean(), 3),
        "years_tested": years_tested,
        "positive_years": positive_years,
        "stability_grade": grade,
    }


def _compact_metric(metric: dict[str, Any]) -> dict[str, Any]:
    keep = [
        "sample_count", "status", "win_rate_pct", "win_rate_ci95", "avg_return_pct",
        "median_return_pct", "profit_factor", "max_drawdown_pct", "stability_grade",
    ]
    return {key: metric.get(key) for key in keep}


def _robust_selection_score(metric: dict[str, Any]) -> float:
    if int(metric.get("sample_count") or 0) < 30:
        return -1e9
    avg_return = float(metric.get("avg_return_pct") or -99.0)
    profit_factor = float(metric.get("profit_factor") or 0.0)
    win_rate = float(metric.get("win_rate_pct") or 0.0)
    drawdown = abs(float(metric.get("max_drawdown_pct") or 0.0))
    return avg_return + (profit_factor - 1.0) * 0.5 + (win_rate - 50.0) * 0.03 - drawdown * 0.01


def walk_forward_family(trades: pd.DataFrame, family: str) -> dict[str, Any]:
    family_trades = trades[trades["family"] == family]
    if family_trades.empty:
        direction = next((item.direction for item in STRATEGIES if item.family == family), "long")
        return {"family": family, "direction": direction, "status": "insufficient", "selections": [], "metrics": _compact_metric(summarize_trades(pd.DataFrame()))}
    direction = str(family_trades.iloc[0].get("direction") or "long")
    years = sorted(int(year) for year in family_trades["year"].dropna().unique())
    selections: list[dict[str, Any]] = []
    test_parts: list[pd.DataFrame] = []
    for test_year in years[1:]:
        # A trade is training evidence only after its exit is observable. A
        # late-December signal that exits in January must not influence the
        # variant selected at the start of that January test year.
        cutoff = pd.Timestamp(year=test_year, month=1, day=1)
        observable_exit = pd.to_datetime(family_trades["exit_date"], errors="coerce")
        training = family_trades[observable_exit < cutoff]
        candidates = []
        for strategy_id, group in training.groupby("strategy_id"):
            metric = summarize_trades(group)
            candidates.append((str(strategy_id), _robust_selection_score(metric), metric))
        candidates.sort(key=lambda item: item[1], reverse=True)
        if not candidates or candidates[0][1] <= -1e8:
            selections.append({"test_year": test_year, "selected_strategy_id": None, "reason": "training_sample_insufficient"})
            continue
        selected_id, score, training_metric = candidates[0]
        test = family_trades[(family_trades["year"] == test_year) & (family_trades["strategy_id"] == selected_id)]
        if not test.empty:
            test_parts.append(test)
        selections.append(
            {
                "test_year": test_year,
                "selected_strategy_id": selected_id,
                "training_score": _finite(score, 4),
                "training": _compact_metric(training_metric),
                "test": _compact_metric(summarize_trades(test)),
            }
        )
    combined = pd.concat(test_parts, ignore_index=True) if test_parts else pd.DataFrame()
    metric = summarize_trades(combined)
    return {
        "family": family,
        "direction": direction,
        "status": "ready" if int(metric.get("sample_count") or 0) >= 30 else "insufficient",
        "selection_rule": "expanding_window_select_then_test_next_calendar_year",
        "selections": selections,
        "metrics": metric,
    }


def _variant_payload(trades: pd.DataFrame, definition: StrategyDefinition, as_of: date) -> dict[str, Any]:
    subset = trades[trades["strategy_id"] == definition.id]
    yearly = [
        {"year": int(year), **_compact_metric(summarize_trades(group))}
        for year, group in subset.groupby("year")
    ]
    regimes = [
        {"regime": str(regime), **_compact_metric(summarize_trades(group))}
        for regime, group in subset.groupby("regime")
    ]
    horizons = {
        f"{horizon}d": _compact_metric(summarize_trades(subset, f"return_{horizon}d_pct"))
        for horizon in HORIZONS
    }
    recent_cutoff = (as_of - timedelta(days=365)).isoformat()
    recent = subset[subset["signal_date"] >= recent_cutoff]
    return {
        "id": definition.id,
        "family": definition.family,
        "label": definition.label,
        "direction": definition.direction,
        "optimized": definition.optimized,
        "description": definition.description,
        "source_urls": list(definition.source_urls),
        "primary_horizon_days": definition.primary_horizon,
        "metrics": summarize_trades(subset),
        "recent_12m": _compact_metric(summarize_trades(recent)),
        "by_year": yearly,
        "by_regime": regimes,
        "horizons": horizons,
    }


def _decision_definitions(
    family_payloads: dict[str, dict[str, Any]],
) -> dict[str, StrategyDefinition]:
    """Use the most recently walk-forward-selected variant for each family."""
    by_id = {definition.id: definition for definition in STRATEGIES}
    by_family: dict[str, list[StrategyDefinition]] = {}
    for definition in STRATEGIES:
        by_family.setdefault(definition.family, []).append(definition)
    selected: dict[str, StrategyDefinition] = {}
    for family, definitions in by_family.items():
        selected_id = next(
            (
                str(item.get("selected_strategy_id"))
                for item in reversed((family_payloads.get(family) or {}).get("selections") or [])
                if item.get("selected_strategy_id") in by_id
            ),
            None,
        )
        fallback = next((item for item in reversed(definitions) if item.optimized), definitions[0])
        selected[family] = by_id.get(selected_id) or fallback
    return selected


def _family_evidence_gate(
    family_payload: dict[str, Any] | None,
    direction: str,
) -> dict[str, Any]:
    """Block actionable advice when net out-of-sample evidence is not positive."""
    metrics = (family_payload or {}).get("metrics") or {}
    sample_count = int(metrics.get("sample_count") or 0)
    avg_return = _finite(metrics.get("avg_return_pct"), 4)
    profit_factor = _finite(metrics.get("profit_factor"), 4)
    win_rate = _finite(metrics.get("win_rate_pct"), 4)
    sample_ok = str(metrics.get("status") or (family_payload or {}).get("status") or "") == "ready" and sample_count >= 30
    expectancy_ok = avg_return is not None and avg_return > 0
    profit_factor_ok = bool(
        (profit_factor is not None and profit_factor > 1.0)
        or (profit_factor is None and win_rate is not None and win_rate >= 100.0)
    )
    passed = sample_ok and expectancy_ok and profit_factor_ok
    reasons: list[str] = []
    if not sample_ok:
        reasons.append("out_of_sample_sample_insufficient")
    if not expectancy_ok:
        reasons.append("out_of_sample_net_expectancy_not_positive")
    if not profit_factor_ok:
        reasons.append("out_of_sample_profit_factor_not_above_one")
    return {
        "status": "pass" if passed else "fail",
        "actionable": passed,
        "direction": direction,
        "sample_count": sample_count,
        "avg_return_pct": avg_return,
        "profit_factor": profit_factor,
        "minimum_sample_count": 30,
        "minimum_avg_return_pct_exclusive": 0.0,
        "minimum_profit_factor_exclusive": 1.0,
        "reason_codes": reasons,
        "note": "樣本外淨期望與 PF 未同時為正時，只保留研究訊號，不提供買進或技術減碼建議。",
    }


def _current_signal_rows(
    features: pd.DataFrame,
    masks: dict[str, pd.Series],
    trades: pd.DataFrame,
    family_payloads: dict[str, dict[str, Any]],
    names: dict[str, str],
) -> list[dict[str, Any]]:
    definitions = {
        definition.id: definition
        for definition in _decision_definitions(family_payloads).values()
    }
    current: list[dict[str, Any]] = []
    for stock_id, original in features.groupby("stock_id", sort=False):
        original = original.sort_values("date")
        if original.empty:
            continue
        for strategy_id, definition in definitions.items():
            positions = np.flatnonzero(masks[strategy_id].loc[original.index].fillna(False).to_numpy())
            if not len(positions):
                continue
            signal_position = int(positions[-1])
            age = len(original) - 1 - signal_position
            if age > (3 if definition.family in {"breakout", "boll_squeeze"} else 0):
                continue
            row = original.iloc[-1]
            close = float(row["close"])
            ma20 = _finite(row.get("ma20"), 4)
            atr = _finite(row.get("atr14"), 4) or close * 0.025
            gap = _finite(row.get("ma20_gap_pct"), 3)
            if definition.direction == "avoid":
                decision = "avoid_or_reduce"
                chase = "do_not_chase"
                entry_range: list[float] = []
                stop = None
                targets: list[float] = []
                risk_reward = None
            else:
                if definition.family in {"breakout", "boll_squeeze"} and age <= 3 and (gap is None or gap <= 8.0) and float(row.get("day_return_pct") or 0) <= 5.0:
                    decision = "buy_on_confirmation"
                    chase = "chase_allowed"
                    breakout_floor = (
                        float(row.get("prior60_high") or close * 0.99)
                        if definition.family == "breakout"
                        else close * 0.99
                    )
                    entry_low = max(breakout_floor, close * 0.99)
                    entry_high = min(close * 1.01, close + atr * 0.5)
                else:
                    decision = "wait_pullback"
                    chase = "pullback_only"
                    centre = ma20 or close * 0.97
                    entry_low, entry_high = centre * 0.99, centre * 1.02
                entry_mid = (entry_low + entry_high) / 2.0
                stop = entry_mid * (1.0 - definition.stop_pct / 100.0)
                targets = [entry_mid * (1.0 + definition.target_pct / 100.0)]
                entry_range = [entry_low, entry_high]
                risk_reward = definition.target_pct / max(definition.stop_pct, 1e-9)
            technical_decision = decision
            evidence_gate = _family_evidence_gate(
                family_payloads.get(definition.family),
                definition.direction,
            )
            if not evidence_gate["actionable"]:
                decision = "wait_backtest_evidence"
                chase = "do_not_chase"
                entry_range = []
                stop = None
                targets = []
                risk_reward = None
            stock_history = trades[
                (trades["stock_id"] == str(stock_id))
                & (trades["strategy_id"] == definition.id)
            ]
            current.append(
                {
                    "stock_id": str(stock_id),
                    "name": names.get(str(stock_id), ""),
                    "strategy_id": strategy_id,
                    "family": definition.family,
                    "signal_date": str(pd.Timestamp(original.iloc[signal_position]["date"]).date()),
                    "signal_age_bars": age,
                    "as_of": str(pd.Timestamp(row["date"]).date()),
                    "close": _finite(close, 2),
                    "regime": str(row.get("regime") or "unknown"),
                    "decision": decision,
                    "technical_decision": technical_decision,
                    "chase": chase,
                    "entry": {
                        "range": [_finite(value, 2) for value in entry_range],
                        "valid_bars": 3 if evidence_gate["actionable"] else 0,
                    },
                    "exit": {
                        "stop": _finite(stop, 2),
                        "targets": [_finite(value, 2) for value in targets],
                        "time_stop_days": definition.primary_horizon if evidence_gate["actionable"] else None,
                        "trailing_stop_pct": 7.0 if evidence_gate["actionable"] else None,
                        "backtest_rule_aligned": True,
                    },
                    "risk_reward": _finite(risk_reward, 2),
                    "evidence_gate": evidence_gate,
                    "is_active_signal": True,
                    "technical": {
                        "ma20": ma20,
                        "ma20_gap_pct": gap,
                        "volume_ratio": _finite(row.get("volume_ratio"), 2),
                        "day_return_pct": _finite(row.get("day_return_pct"), 2),
                    },
                    "backtest": {
                        "stock": _compact_metric(summarize_trades(stock_history)),
                        "walk_forward_market": _compact_metric(
                            (family_payloads.get(definition.family) or {}).get("metrics") or {}
                        ),
                    },
                }
            )
    current.sort(
        key=lambda item: (
            item["decision"] == "avoid_or_reduce",
            ((item.get("backtest") or {}).get("walk_forward_market") or {}).get("avg_return_pct") or -999,
        ),
        reverse=True,
    )
    return current


def _stock_decision_rows(
    features: pd.DataFrame,
    current_signals: list[dict[str, Any]],
    trades: pd.DataFrame,
    family_payloads: dict[str, dict[str, Any]],
    names: dict[str, str],
) -> list[dict[str, Any]]:
    """Return exactly one point-in-time decision for every covered stock.

    An inactive row is intentionally a wait decision, not a synthetic entry.
    Its stock metric describes how the regime-appropriate strategy family did
    on that stock *when it actually triggered* in history.
    """
    active_by_stock: dict[str, list[dict[str, Any]]] = {}
    for item in current_signals:
        active_by_stock.setdefault(str(item.get("stock_id") or ""), []).append(item)

    decision_by_family = _decision_definitions(family_payloads)
    decisions: list[dict[str, Any]] = []
    for stock_id, group in features.groupby("stock_id", sort=False):
        sid = str(stock_id)
        candidates = active_by_stock.get(sid, [])
        if candidates:
            # Distribution warnings are vetoes. Otherwise prefer the active
            # strategy with the stronger walk-forward net expectancy.
            chosen = max(
                candidates,
                key=lambda item: (
                    2 if item.get("decision") == "avoid_or_reduce" else 1,
                    float(
                        (((item.get("backtest") or {}).get("walk_forward_market") or {}).get("avg_return_pct"))
                        or -999.0
                    ),
                ),
            )
            decisions.append(dict(chosen))
            continue

        latest = group.sort_values("date").iloc[-1]
        trend = str(latest.get("trend_regime") or "range")
        family = "floor_reversal" if trend == "bear" else "ma20_pullback" if trend == "range" else "breakout"
        definition = decision_by_family[family]
        stock_history = trades[
            (trades["stock_id"] == sid)
            & (trades["strategy_id"] == definition.id)
        ]
        evidence_gate = _family_evidence_gate(family_payloads.get(family), definition.direction)
        decisions.append(
            {
                "stock_id": sid,
                "name": names.get(sid, ""),
                "strategy_id": definition.id,
                "family": family,
                "signal_date": None,
                "signal_age_bars": None,
                "as_of": str(pd.Timestamp(latest["date"]).date()),
                "close": _finite(latest.get("close"), 2),
                "regime": str(latest.get("regime") or "unknown"),
                "decision": "wait_for_signal",
                "chase": "do_not_chase",
                "is_active_signal": False,
                "entry": {
                    "range": [],
                    "valid_bars": 0,
                    "trigger": definition.description,
                },
                "exit": {
                    "stop": None,
                    "targets": [],
                    "time_stop_days": definition.primary_horizon,
                    "trailing_stop_pct": 7.0,
                    "backtest_rule_aligned": True,
                },
                "risk_reward": None,
                "evidence_gate": evidence_gate,
                "technical": {
                    "ma20": _finite(latest.get("ma20"), 4),
                    "ma20_gap_pct": _finite(latest.get("ma20_gap_pct"), 3),
                    "volume_ratio": _finite(latest.get("volume_ratio"), 2),
                    "day_return_pct": _finite(latest.get("day_return_pct"), 2),
                },
                "backtest": {
                    "stock": _compact_metric(summarize_trades(stock_history)),
                    "walk_forward_market": _compact_metric(
                        (family_payloads.get(family) or {}).get("metrics") or {}
                    ),
                },
            }
        )
    return decisions


def _apply_current_chip_confirmations(
    db: Session,
    as_of: date,
    decisions: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Overlay recent chip rules without pretending they have five-year history."""
    branch_map = bulk_branch_nets(db, as_of, (5,))
    retail_map = bulk_custodian_structure(db, as_of)
    custodian_map = bulk_custodian_change(db, as_of)
    trust_map = bulk_trust_metrics(db, as_of)
    output: list[dict[str, Any]] = []
    for original in decisions:
        item = dict(original)
        sid = str(item.get("stock_id") or "")
        branch_net = (branch_map.get(sid) or {}).get(5)
        retail = retail_map.get(sid) or {}
        retail_change = retail.get("small_people_change") if retail.get("available") else None
        custodian = custodian_map.get(sid) or {}
        custodian_change = custodian.get("delta")
        trust_net_2d = (trust_map.get(sid) or {}).get("net_2d_lots")
        states = [
            {
                "id": "main_5d_buy",
                "state": "unknown" if branch_net is None else "pass" if float(branch_net) > 0 else "fail",
                "value": _finite(branch_net, 2),
                "source": "broker_branch",
            },
            {
                "id": "retail_selling",
                "state": "unknown" if retail_change is None else "pass" if float(retail_change) < 0 else "fail",
                "value": _finite(retail_change, 0),
                "source": "tdcc_small_accounts_levels_1_5",
            },
            {
                "id": "custodian_accounts_decreasing",
                "state": "unknown" if custodian_change is None else "pass" if float(custodian_change) < 0 else "fail",
                "value": _finite(custodian_change, 0),
                "source": "tdcc_total_accounts",
            },
        ]
        available = sum(1 for state in states if state["state"] != "unknown")
        passed = sum(1 for state in states if state["state"] == "pass")
        item.setdefault("technical_decision", str(item.get("decision") or ""))
        item["chip_confirmation"] = {
            "status": "pass" if available == 3 and passed == 3 else "insufficient" if available < 3 else "fail",
            "pass_count": passed,
            "available_count": available,
            "required_count": 3,
            "factors": states,
            "coverage_note": "近期分點與 TDCC 疊加確認；不屬於五年技術回測樣本",
        }
        exit_triggered = bool(
            branch_net is not None
            and trust_net_2d is not None
            and float(branch_net) < 0
            and float(trust_net_2d) < 0
        )
        item["exit_alert"] = {
            "triggered": exit_triggered,
            "rule": "broker_branch_5d_and_investment_trust_2d_both_sell",
            "factors": [
                {
                    "id": "main_5d_sell",
                    "state": "unknown" if branch_net is None else "pass" if float(branch_net) < 0 else "fail",
                    "value": _finite(branch_net, 2),
                    "source": "broker_branch",
                },
                {
                    "id": "trust_2d_sell",
                    "state": "unknown" if trust_net_2d is None else "pass" if float(trust_net_2d) < 0 else "fail",
                    "value": _finite(trust_net_2d, 2),
                    "source": "institutional_daily",
                },
            ],
            "trust_holding_over_15pct": "unavailable_no_authoritative_holding_series",
        }
        if item.get("decision") in {"buy_on_confirmation", "wait_pullback"} and not (available == 3 and passed == 3):
            item["decision"] = "wait_chip_confirmation"
            item["chase"] = "do_not_chase"
        output.append(item)
    return output


def build_strategy_lab_payload(db: Session, as_of: date | None = None) -> dict[str, Any]:
    if as_of is None:
        row = db.execute(
            text(
                """
                SELECT MAX(date) FROM kline_technical
                WHERE open IS NOT NULL AND high IS NOT NULL
                  AND low IS NOT NULL AND close IS NOT NULL
                  AND open>0 AND high>0 AND low>0 AND close>0
                  AND volume IS NOT NULL AND volume>0
                """
            )
        ).fetchone()
        if not row or row[0] is None:
            return {"status": "unavailable", "reason": "no_kline_data", "model_version": MODEL_VERSION}
        as_of = row[0] if isinstance(row[0], date) else date.fromisoformat(str(row[0])[:10])
    start = as_of - timedelta(days=365 * 5 + 180)
    query = text(
        """
        SELECT k.stock_id, k.date, k.open, k.high, k.low, k.close, k.volume
        FROM kline_technical k
        JOIN stock_basic s ON s.stock_id=k.stock_id
        WHERE k.date BETWEEN :start AND :end
          AND LENGTH(k.stock_id)=4
          AND k.stock_id GLOB '[0-9][0-9][0-9][0-9]'
          AND k.open IS NOT NULL AND k.high IS NOT NULL
          AND k.low IS NOT NULL AND k.close IS NOT NULL
          AND k.open>0 AND k.high>0 AND k.low>0 AND k.close>0
          AND k.volume IS NOT NULL AND k.volume>0
        ORDER BY k.stock_id, k.date
        """
    )
    raw = pd.read_sql_query(query, db.connection(), params={"start": start, "end": as_of})
    if raw.empty:
        return {"status": "unavailable", "reason": "no_eligible_kline_data", "model_version": MODEL_VERSION}
    names = {
        str(row[0]): str(row[1] or "")
        for row in db.execute(text("SELECT stock_id, name FROM stock_basic")).fetchall()
    }
    features, market = build_kline_features(raw)
    trades, skipped = evaluate_strategy_records(features)
    evaluation_start = as_of - timedelta(days=365 * 5)
    if not trades.empty:
        trades = trades[trades["signal_date"] >= evaluation_start.isoformat()].reset_index(drop=True)
    if trades.empty:
        return {
            "status": "unavailable",
            "reason": "no_strategy_trades",
            "model_version": MODEL_VERSION,
            "as_of": str(as_of),
        }
    variants = [_variant_payload(trades, definition, as_of) for definition in STRATEGIES]
    families = {definition.family for definition in STRATEGIES}
    family_payloads = {family: walk_forward_family(trades, family) for family in sorted(families)}
    family_evidence_gates = {
        family: _family_evidence_gate(payload, str(payload.get("direction") or "long"))
        for family, payload in family_payloads.items()
    }
    masks = strategy_masks(features)
    current = _current_signal_rows(features, masks, trades, family_payloads, names)
    stock_decisions = _stock_decision_rows(features, current, trades, family_payloads, names)
    current_count = len(current)
    overlaid = _apply_current_chip_confirmations(db, as_of, [*current, *stock_decisions])
    current = overlaid[:current_count]
    stock_decisions = overlaid[current_count:]
    recent_market = market.tail(1).to_dict("records")
    branch_coverage = db.execute(
        text(
            """
            SELECT MIN(date), MAX(date), COUNT(DISTINCT date), COUNT(DISTINCT stock_id)
            FROM daily_chip
            WHERE date<=:as_of
            """
        ),
        {"as_of": as_of},
    ).fetchone()
    institutional_coverage = db.execute(
        text(
            """
            SELECT MIN(date), MAX(date), COUNT(DISTINCT date), COUNT(DISTINCT stock_id)
            FROM institutional_daily
            WHERE date<=:as_of
            """
        ),
        {"as_of": as_of},
    ).fetchone()
    branch_stock_rows = db.execute(
        text(
            """
            SELECT stock_id, COUNT(DISTINCT date) AS days_n
            FROM daily_chip
            WHERE date BETWEEN :start AND :as_of
            GROUP BY stock_id
            """
        ),
        {"start": as_of - timedelta(days=90), "as_of": as_of},
    ).fetchall()
    branch_stock_days = [int(row[1] or 0) for row in branch_stock_rows]
    bars_per_stock = features.groupby("stock_id").size()
    payload = {
        "status": "ready",
        "model_version": MODEL_VERSION,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "as_of": str(as_of),
        "decision_use": "作為入場／出場研究輔助，不是獲利保證",
        "evidence_policy": {
            "rule": "actionable_only_when_walk_forward_net_expectancy_positive_and_profit_factor_above_one",
            "actionable_family_count": sum(1 for item in family_evidence_gates.values() if item["actionable"]),
            "family_count": len(family_evidence_gates),
            "family_gates": family_evidence_gates,
        },
        "regime": _json_ready(recent_market[0]) if recent_market else {},
        "methodology": {
            "signal_timing": "day_t_after_close",
            "entry_timing": "next_trading_day_open",
            "costs": {
                "buy_commission_pct": BUY_COMMISSION_PCT,
                "sell_commission_pct": SELL_COMMISSION_PCT,
                "sell_tax_pct": SELL_TAX_PCT,
                "slippage_bps_per_side": SLIPPAGE_BPS_PER_SIDE,
                "round_trip_explicit_cost_pct": ROUND_TRIP_COST_PCT,
                "assumption": "standard full commission on both sides; broker discounts are not assumed",
                "source_urls": list(COST_SOURCES.values()),
            },
            "same_bar_stop_target": "conservative_stop_first",
            "selection": "source_rule_and_predeclared_variant; expanding-window selection then next-year test",
            "win_rate_interval": "Wilson 95%",
            "max_drawdown": "equal-weight exit-date cohort curve; overlapping signals are not a deployable portfolio",
            "price_basis": "stored OHLC; returns are price returns and may not include cash dividends",
            "missing_data": "missing factors are unavailable, never zero-filled",
            "current_chip_confirmation": {
                "rule": "all_three_required_before_long_entry",
                "factors": ["broker_branch_5d_net_buy", "tdcc_small_accounts_decrease", "tdcc_total_accounts_decrease"],
                "history_boundary": "recent overlay only; excluded from five-year technical metrics",
            },
        },
        "coverage": {
            "kline_rows": int(len(raw)),
            "feature_rows": int(len(features)),
            "stocks": int(features["stock_id"].nunique()),
            "first_date": str(features["date"].min().date()),
            "last_date": str(features["date"].max().date()),
            "evaluation_first_date": evaluation_start.isoformat(),
            "evaluation_years": 5,
            "stocks_with_1200_bars": int((bars_per_stock >= 1200).sum()),
            "underfilled_or_recent_listings": int((bars_per_stock < 1200).sum()),
            "branch": {
                "first_date": str(branch_coverage[0])[:10] if branch_coverage and branch_coverage[0] else None,
                "last_date": str(branch_coverage[1])[:10] if branch_coverage and branch_coverage[1] else None,
                "trading_days": int(branch_coverage[2] or 0) if branch_coverage else 0,
                "stocks": int(branch_coverage[3] or 0) if branch_coverage else 0,
                "target_trading_days": 45,
                "stocks_with_45_days": sum(1 for value in branch_stock_days if value >= 45),
                "median_stock_days": _finite(np.median(branch_stock_days) if branch_stock_days else None, 1),
            },
            "institutional": {
                "first_date": str(institutional_coverage[0])[:10] if institutional_coverage and institutional_coverage[0] else None,
                "last_date": str(institutional_coverage[1])[:10] if institutional_coverage and institutional_coverage[1] else None,
                "trading_days": int(institutional_coverage[2] or 0) if institutional_coverage else 0,
                "stocks": int(institutional_coverage[3] or 0) if institutional_coverage else 0,
            },
            "branch_note": "Five-year results are technical baselines. Broker-branch history is a separate recent overlay and must not be presented as five-year evidence.",
            "skipped_trades": skipped,
        },
        "variants": variants,
        "families": list(family_payloads.values()),
        "current_count": len(current),
        "current_signals": current,
        "decision_count": len(stock_decisions),
        "stock_decisions": stock_decisions,
        "sources": [
            {"url": url, "role": key, "kind": "public_strategy_reference"}
            for key, url in SOURCES.items()
        ] + [
            {"url": url, "role": key, "kind": "official_transaction_cost"}
            for key, url in COST_SOURCES.items()
        ] + [
            {"url": url, "role": key, "kind": "validation_research"}
            for key, url in VALIDATION_SOURCES.items()
        ],
        "limitations": [
            "公開文章的成功案例不是可稽核的總勝率；本頁數字全由專案資料獨立計算。",
            "五年回測只包含能以 K 線還原的技術基線；分點／TDCC／法人完整策略只能在各自實際歷史覆蓋內驗證。",
            "受除權息、漲跌停、停牌與未還原價格影響的交易需再以逐筆或還原資料複核。",
            "調參後表現可能過度擬合；因此同時顯示原始規則、優化版、逐年與 walk-forward 樣本外結果。",
            "股票池以目前仍在 stock_basic 的上市櫃股票為主，可能存在下市櫃標的未納入的存活者偏誤。",
        ],
    }
    return _json_ready(payload)


def ensure_strategy_lab_table(db: Session) -> None:
    db.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS strategy_lab_snapshot (
              as_of TEXT PRIMARY KEY,
              model_version TEXT NOT NULL,
              generated_at TEXT NOT NULL,
              payload_json TEXT NOT NULL
            )
            """
        )
    )
    db.commit()


def _strategy_source_watermark(db: Session) -> dict[str, dict[str, Any]]:
    """Return compact authority watermarks used to invalidate same-day caches."""
    inspector = sa_inspect(db.get_bind())
    output: dict[str, dict[str, Any]] = {}
    value_columns = {
        "kline_technical": ("open", "high", "low", "close", "volume"),
        "daily_chip": ("price", "buy", "sell"),
        "institutional_daily": ("buy", "sell"),
        "custodian_shareholders": ("people", "percent", "unit"),
    }
    for table_name, columns in value_columns.items():
        if not inspector.has_table(table_name):
            continue
        sum_sql = ", ".join(
            f"ROUND(COALESCE(SUM(CAST({column} AS REAL)),0),6) AS {column}_sum"
            for column in columns
        )
        weighted_sql = ", ".join(
            f"ROUND(COALESCE(SUM(((rowid % 1000003)+1)*COALESCE(CAST({column} AS REAL),0)),0),6) AS {column}_weighted"
            for column in columns
        )
        row = db.execute(
            text(
                f"SELECT COUNT(*) AS rows_n, MAX(date) AS last_date, MAX(rowid) AS last_rowid, "
                f"{sum_sql}, {weighted_sql} FROM {table_name}"
            )
        ).fetchone()
        output[table_name] = {
            "rows": int(row[0] or 0) if row else 0,
            "last_date": str(row[1])[:10] if row and row[1] is not None else None,
            "last_rowid": int(row[2] or 0) if row else 0,
            "value_sums": {
                column: float(row[3 + idx] or 0.0) if row else 0.0
                for idx, column in enumerate(columns)
            },
            "weighted_sums": {
                column: float(row[3 + len(columns) + idx] or 0.0) if row else 0.0
                for idx, column in enumerate(columns)
            },
        }
    return output


def get_strategy_lab_snapshot(db: Session, force: bool = False) -> dict[str, Any]:
    ensure_strategy_lab_table(db)
    latest = db.execute(
        text(
            """
                SELECT MAX(date) FROM kline_technical
                WHERE open IS NOT NULL AND high IS NOT NULL
                  AND low IS NOT NULL AND close IS NOT NULL
                  AND open>0 AND high>0 AND low>0 AND close>0
                  AND volume IS NOT NULL AND volume>0
            """
        )
    ).scalar_one_or_none()
    if latest is None:
        return {"status": "unavailable", "reason": "no_kline_data", "model_version": MODEL_VERSION}
    as_of = str(latest)[:10]
    source_watermark = _strategy_source_watermark(db)
    if not force:
        cached = db.execute(
            text(
                """
                SELECT payload_json FROM strategy_lab_snapshot
                WHERE as_of=:as_of AND model_version=:version
                """
            ),
            {"as_of": as_of, "version": MODEL_VERSION},
        ).scalar_one_or_none()
        if cached:
            try:
                cached_payload = json.loads(str(cached))
                if cached_payload.get("source_watermark") == source_watermark:
                    return cached_payload
            except Exception:
                pass
    payload = {
        **build_strategy_lab_payload(db, date.fromisoformat(as_of)),
        "source_watermark": source_watermark,
    }
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    db.execute(
        text(
            """
            INSERT INTO strategy_lab_snapshot(as_of, model_version, generated_at, payload_json)
            VALUES(:as_of, :version, :generated_at, :payload)
            ON CONFLICT(as_of) DO UPDATE SET
              model_version=excluded.model_version,
              generated_at=excluded.generated_at,
              payload_json=excluded.payload_json
            """
        ),
        {
            "as_of": as_of,
            "version": MODEL_VERSION,
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "payload": encoded,
        },
    )
    db.execute(
        text(
            """
            DELETE FROM strategy_lab_snapshot
            WHERE as_of NOT IN (
              SELECT as_of FROM strategy_lab_snapshot ORDER BY as_of DESC LIMIT 5
            )
            """
        )
    )
    db.commit()
    return payload


def get_cached_strategy_lab_payload(db: Session) -> dict[str, Any] | None:
    """Read the latest persisted snapshot without triggering a five-year rebuild."""
    ensure_strategy_lab_table(db)
    cached = db.execute(
        text(
            """
            SELECT payload_json FROM strategy_lab_snapshot
            WHERE model_version=:version
            ORDER BY as_of DESC LIMIT 1
            """
        ),
        {"version": MODEL_VERSION},
    ).scalar_one_or_none()
    if not cached:
        return None
    try:
        return json.loads(str(cached))
    except Exception:
        return None


def get_cached_strategy_decision(db: Session, stock_id: str) -> dict[str, Any] | None:
    """Read one latest persisted decision without triggering a rebuild."""
    payload = get_cached_strategy_lab_payload(db)
    if not payload:
        return None
    sid = str(stock_id)
    return next(
        (
            item
            for item in (payload.get("stock_decisions") or payload.get("current_signals") or [])
            if str(item.get("stock_id") or "") == sid
        ),
        None,
    )
