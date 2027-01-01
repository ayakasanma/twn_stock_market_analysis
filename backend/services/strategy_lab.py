"""Point-in-time, cost-aware strategy research and decision snapshots.

The production site is static, so this module computes one market-wide snapshot
inside GitHub Actions and stores only compact aggregates/current decisions. Raw
trades stay in memory and are never exported as one file per stock or strategy.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
import hashlib
import json
import math
from typing import Any, Iterable

import numpy as np
import pandas as pd
from sqlalchemy import inspect as sa_inspect, text
from sqlalchemy.orm import Session

from backend.services.screening_bulk import (
    MAX_TDCC_STALE_DAYS,
    bulk_branch_nets,
    bulk_custodian_change,
    bulk_custodian_structure,
    bulk_institutional_5d_net,
    bulk_trust_metrics,
)


MODEL_VERSION = "open-data-strategy-research-v9"
HORIZONS = (1, 3, 5, 10, 20)
BUY_COMMISSION_PCT = 0.1425
SELL_COMMISSION_PCT = 0.1425
SELL_TAX_PCT = 0.3
SLIPPAGE_BPS_PER_SIDE = 10.0
ROUND_TRIP_COST_PCT = BUY_COMMISSION_PCT + SELL_COMMISSION_PCT + SELL_TAX_PCT
ADDITIONAL_STRESS_COST_PCT = 0.20
NEXT_OPEN_RESEARCH_FAMILIES = {"trend_filtered_reversion", "annual_high_proximity"}
NEXT_OPEN_HOLD_FAMILIES = {"persistent_momentum", "signed_volume_continuation"}
CONFIRMATION_ORDER_VERSION = "buy_stop_limit_p1_p3_v1"
CONFIRMATION_ORDER_FAMILIES = frozenset(
    {
        "annual_high_proximity",
        "ma20_pullback",
        "signed_volume_continuation",
    }
)
CONFIRMATION_ORDER_TRIGGER_PCT = 1.0
CONFIRMATION_ORDER_LIMIT_CAP_PCT = 3.0
CONFIRMATION_ORDER_BUY_SLIPPAGE_BPS = 15.0
CONFIRMATION_ORDER_STRESS_BUY_SLIPPAGE_BPS = 30.0
CONFIRMATION_ORDER_VALID_SESSIONS = 1

MARKET_VIEW_CALIBRATION_ID = "mv_ahp_downside_vol_v2"
ANNUAL_HIGH_PROXIMITY_CENTER = 0.75
ANNUAL_HIGH_PROXIMITY_HALF_WIDTH = 0.25
MARKET_VIEW_CALIBRATED_OHLCV_WEIGHTS = {
    "annual_high_proximity": 0.60,
    "volatility": 0.40,
}
_MARKET_VIEW_WEIGHTS = {
    "annual_high_proximity": 0.54,
    "volatility": 0.36,
    "theme_opportunity": 0.10,
}

# Strategy research uses a segmented copy of the raw chart history.  A long
# no-trade interval is not one trading day, and a very large price-basis jump
# can be a suspension/corporate-action/source splice rather than investable
# return.  Keep the raw OHLC rows for charts, but never bridge these boundaries
# when building returns, labels, rolling features, or market breadth.
RESEARCH_MAX_CONSECUTIVE_GAP_DAYS = 14
RESEARCH_MAX_ABS_RAW_RETURN_PCT = 35.0
RESEARCH_MAX_LATEST_BAR_LAG_DAYS = 7
RESEARCH_MIN_POST_DISCONTINUITY_BARS = 20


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
    exit_policy: str = "bracket_trailing"


SOURCES = {
    "pocket": "https://smart.businessweekly.com.tw/Books/detail2.aspx?id=56668",
    "main_trust": "https://smart.businessweekly.com.tw/Reading/WebArticle.aspx?id=7007906",
    "branch": "https://smarttest.businessweekly.com.tw/Magazine/detail.aspx?id=7009257&p=2",
    "system": "https://cmnews.com.tw/article/warrant-cdafbd70-2dc3-11e9-a56c-93c5cf94907d",
    "bollinger": "https://cmnews.com.tw/article/warrant-d16cbc5c-d95b-11ef-96a0-4b37c3f816e1",
    "floor": "https://smart.businessweekly.com.tw/Books/detail2.aspx?id=56667",
    "regime": "https://cmnews.com.tw/article/warrant-de016f70-2e68-11e4-a624-111e92b86ae7",
    "persistent_momentum_research": "https://www.sciencedirect.com/science/article/pii/S0927538X23000094",
    "signed_volume_research": "https://www.sciencedirect.com/science/article/abs/pii/S0927538X17301221",
    "finlab_momentum": "https://finlab.finance/blog/momentum-strategy",
    "finlab_exit_timing": "https://www.finlab.tw/edge-ratio-follow-application/",
    "short_term_reversal_research": "https://onlinelibrary.wiley.com/doi/10.1111/j.1540-6261.1990.tb05110.x",
    "liquidity_reversal_research": "https://www.nber.org/papers/w30917",
    "annual_high_research": "https://www.bauer.uh.edu/tgeorge/papers/gh4-paper.pdf",
}

COST_SOURCES = {
    "commission": "https://www.twse.com.tw/zh/about/company/guide.html",
    "transaction_tax": "https://www.etax.nat.gov.tw/etwmain/tax-info/understanding/tax-knowledge/rwG2M1N",
}

VALIDATION_SOURCES = {
    "backtest_overfitting": "https://escholarship.org/uc/item/4hn4t174",
    "anomaly_trading_costs": "https://www.nber.org/papers/w20721",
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
        "breakout_hold20", "breakout", "量價突破＋20 日趨勢持有", "long", True, 20, 20.0, 0.0, 21,
        "量價突破與非追高條件成立後，以 20 日時間出場保留趨勢，只保留 20% 災難停損且不設固定停利或移動停利。",
        (SOURCES["system"], SOURCES["finlab_exit_timing"]),
        "time_or_emergency_stop",
    ),
    StrategyDefinition(
        "breakout_trend_hold20", "breakout", "量價突破＋中期多頭 20 日持有", "long", True, 20, 20.0, 0.0, 20,
        "60 日量價突破搭配 20 日成交值中位數達 2,000 萬元、站上季線且月線高於季線、非空頭盤勢，以 20 日時間出場與 20% 災難停損保留完整突破動能。",
        (SOURCES["pocket"], SOURCES["system"], SOURCES["finlab_exit_timing"]),
        "time_or_emergency_stop",
    ),
    StrategyDefinition(
        "boll_squeeze_base", "boll_squeeze", "布林窄帶突破基線", "long", False, 10, 5.0, 10.0, 10,
        "前一日布林帶寬低於 5%，當日收盤突破上軌且月線日斜率至少 0.4%。",
        (SOURCES["bollinger"],),
    ),
    StrategyDefinition(
        "boll_squeeze_confirmed", "boll_squeeze", "布林收斂＋量價確認", "long", True, 10, 5.0, 10.0, 10,
        "前一日布林帶寬低於 10%（修正舊版與月線斜率矛盾條件）、收盤突破上軌、月線向上、站上季線且月線高於季線、成交值充足、適度放量與非空頭盤勢。",
        (SOURCES["bollinger"], SOURCES["system"]),
    ),
    StrategyDefinition(
        "boll_squeeze_hold20", "boll_squeeze", "布林收斂突破＋20 日趨勢持有", "long", True, 20, 15.0, 0.0, 20,
        "布林收斂量價確認成立後，以 20 日時間出場與 15% 災難停損追蹤波動擴張趨勢，不設固定停利或移動停利。",
        (SOURCES["bollinger"], SOURCES["finlab_exit_timing"]),
        "time_or_emergency_stop",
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
        "ma20_pullback_hold20", "ma20_pullback", "月線拉回＋長多量價 20 日持有", "long", True, 20, 15.0, 0.0, 20,
        "月線拉回加上季線高於半年線、20 日成交值中位數達 2,000 萬元、20 日方向成交量偏多、當日收紅且非空頭盤勢，改以 20 日時間出場與 15% 災難停損。",
        (SOURCES["system"], SOURCES["signed_volume_research"], SOURCES["finlab_exit_timing"]),
        "time_or_emergency_stop",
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
        "floor_reversal_hold20", "floor_reversal", "地板反轉＋20 日修復持有", "long", True, 20, 15.0, 0.0, 21,
        "地板反轉訊號後給予 20 日均值修復時間，只保留 15% 災難停損且不以短目標或移動停利截斷反彈。",
        (SOURCES["floor"], SOURCES["short_term_reversal_research"]),
        "time_or_emergency_stop",
    ),
    StrategyDefinition(
        "distribution_warning_base", "distribution_warning", "高檔量價轉弱警示", "avoid", False, 5, 0.0, 0.0, 5,
        "短線漲多後出現爆量黑 K，評估未來下跌率；這是避開訊號，不是假設可放空。",
        (SOURCES["branch"], SOURCES["main_trust"]),
        "avoidance_horizon",
    ),
    StrategyDefinition(
        "distribution_warning_confirmed", "distribution_warning", "高檔轉弱＋盤勢確認", "avoid", True, 5, 0.0, 0.0, 5,
        "高檔量價轉弱再要求跌破 5MA 或非多頭盤勢，降低過早警示。",
        (SOURCES["branch"], SOURCES["regime"]),
        "avoidance_horizon",
    ),
    StrategyDefinition(
        "distribution_warning_short3d", "distribution_warning", "高檔爆量黑 K 3 日短線警示", "avoid", True, 3, 0.0, 0.0, 5,
        "高檔爆量黑 K 搭配 20 日成交值中位數達 2,000 萬元，聚焦 3 日短線回吐風險避開效益。",
        (SOURCES["branch"], SOURCES["main_trust"]),
        "avoidance_horizon",
    ),
    StrategyDefinition(
        "persistent_momentum_base", "persistent_momentum", "報酬持續性動能基線", "long", False, 20, 8.0, 16.0, 21,
        "六個月中至少五個月正報酬、126 日動能居市場前 20%，且維持季線之上。",
        (SOURCES["persistent_momentum_research"], SOURCES["finlab_momentum"]),
    ),
    StrategyDefinition(
        "persistent_momentum_regime", "persistent_momentum", "持續性動能＋盤勢流動性", "long", True, 20, 7.0, 15.0, 21,
        "持續性動能再要求非空頭、成交值充足、當日未過度追高，檢驗台股狀態依賴性。",
        (SOURCES["persistent_momentum_research"], SOURCES["regime"]),
    ),
    StrategyDefinition(
        "persistent_momentum_hold20", "persistent_momentum", "持續性動能＋20 日趨勢持有", "long", True, 20, 20.0, 0.0, 21,
        "持續性動能成立後以 20 日時間出場檢驗報酬延續，只保留 20% 災難停損且取消固定停利與移動停利。",
        (SOURCES["persistent_momentum_research"], SOURCES["finlab_momentum"]),
        "time_or_emergency_stop",
    ),
    StrategyDefinition(
        "persistent_momentum_regime_hold20", "persistent_momentum", "持續性動能＋盤勢 20 日持有", "long", True, 20, 20.0, 0.0, 21,
        "沿用既定盤勢與非追高動能條件（非空頭、126 日前 15%、當日漲跌幅介於 -4%～5%），改以 20 日時間出場與 20% 災難停損保留趨勢。",
        (SOURCES["persistent_momentum_research"], SOURCES["regime"], SOURCES["finlab_momentum"]),
        "time_or_emergency_stop",
    ),
    StrategyDefinition(
        "signed_volume_base", "signed_volume_continuation", "Signed-volume 延續基線", "long", False, 20, 7.0, 14.0, 15,
        "20 日方向成交量明顯偏多、20 日報酬為正且多頭排列，測試量價延續而非單日爆量。",
        (SOURCES["signed_volume_research"],),
    ),
    StrategyDefinition(
        "signed_volume_confirmed", "signed_volume_continuation", "Signed-volume＋非追高確認", "long", True, 20, 6.5, 13.0, 15,
        "方向成交量延續再排除空頭、極端漲幅與過度爆量，保留可成交的趨勢段。",
        (SOURCES["signed_volume_research"], SOURCES["regime"]),
    ),
    StrategyDefinition(
        "signed_volume_hold20", "signed_volume_continuation", "Signed-volume＋20 日趨勢持有", "long", True, 20, 20.0, 0.0, 21,
        "方向成交量延續後以 20 日時間出場觀察量價持續性，只保留 20% 災難停損且不設固定停利或移動停利。",
        (SOURCES["signed_volume_research"],),
        "time_or_emergency_stop",
    ),
    StrategyDefinition(
        "signed_volume_confirmed_hold20", "signed_volume_continuation", "Signed-volume＋流動性 20 日持有", "long", True, 20, 20.0, 0.0, 20,
        "方向成交量達 0.30 以上、非空頭盤勢且 20 日成交值中位數達 2,000 萬元，不設單日漲幅與爆量上限，改以 20 日時間出場與 20% 災難停損保留趨勢段。",
        (SOURCES["signed_volume_research"], SOURCES["regime"]),
        "time_or_emergency_stop",
    ),
    StrategyDefinition(
        "trend_filtered_reversion_base", "trend_filtered_reversion", "上升趨勢短線超跌基線", "long", False, 10, 8.0, 0.0, 10,
        "半年線向上且股價與季線仍在半年線上，五日跌幅介於 3%～10%；20 日成交值中位數至少 2,000 萬元。隔日開盤評估，持有 10 日或 8% 停損。",
        (SOURCES["liquidity_reversal_research"],), "time_or_emergency_stop",
    ),
    StrategyDefinition(
        "trend_filtered_reversion_deep", "trend_filtered_reversion", "上升趨勢＋較深超跌", "long", True, 10, 8.0, 0.0, 10,
        "相同長趨勢、流動性與出場規則，僅將五日跌幅固定為 5%～10%；不以事後績效重新搜尋門檻。",
        (SOURCES["liquidity_reversal_research"],), "time_or_emergency_stop",
    ),
    StrategyDefinition(
        "annual_high_proximity_base", "annual_high_proximity", "年度高點附近趨勢基線", "long", False, 20, 12.0, 0.0, 20,
        "至少 252 根連續有效日 K，收盤距期間最高價不超過 5%，股價在季線上且季線高於半年線，20 日成交值中位數至少 2,000 萬元；隔日開盤，持有 20 日或 12% 停損。",
        (SOURCES["annual_high_research"],), "time_or_emergency_stop",
    ),
    StrategyDefinition(
        "annual_high_proximity_tight", "annual_high_proximity", "年度高點＋近高 2%", "long", True, 20, 12.0, 0.0, 20,
        "相同長趨勢、流動性與出場規則，僅將距 252 根最高價固定為 2%；不要求當日突破或爆量，與既有突破訊號分開檢驗。",
        (SOURCES["annual_high_research"],), "time_or_emergency_stop",
    ),
)


def _finite(value: Any, digits: int = 4) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return round(number, digits) if math.isfinite(number) else None


def _finite_raw(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _safe_mean_np(arr: np.ndarray) -> float | None:
    if len(arr) == 0:
        return None
    with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
        val = float(arr.mean())
        if math.isfinite(val):
            return val
        val = float(np.sum(arr / float(len(arr))))
        return val if math.isfinite(val) else None


def _canonical_iso_date(value: Any) -> str | None:
    if value is None or isinstance(value, (bool, bytes, bytearray)):
        return None
    if isinstance(value, pd.Timestamp):
        if pd.isna(value):
            return None
        return value.date().isoformat()
    if isinstance(value, np.datetime64):
        ts = pd.Timestamp(value)
        if pd.isna(ts):
            return None
        return ts.date().isoformat()
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, str):
        s = value.strip()
        if (
            len(s) >= 10
            and s[4] == "-"
            and s[7] == "-"
            and s[:4].isdigit()
            and s[5:7].isdigit()
            and s[8:10].isdigit()
            and (len(s) == 10 or s[10] in (" ", "T"))
        ):
            prefix = s[:10]
            try:
                date.fromisoformat(prefix)
            except (ValueError, OverflowError):
                return None
            return prefix
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    return None


def _coerce_canonical_dates(values: Any) -> pd.Series:
    """Coerce dates/timestamps safely to midnight datetime64[ns], turning invalid calendar dates into NaT."""
    series = values if isinstance(values, pd.Series) else pd.Series(values)
    if series.empty:
        return pd.Series(pd.NaT, index=series.index, dtype="datetime64[ns]")
    if pd.api.types.is_datetime64_any_dtype(series):
        ts = series.dt.tz_localize(None) if getattr(series.dt, "tz", None) is not None else series
        return ts.dt.normalize().astype("datetime64[ns]")
    try:
        unique_vals = pd.unique(series)
        mapping: dict[Any, pd.Timestamp] = {}
        for val in unique_vals:
            iso = _canonical_iso_date(val)
            if iso is None:
                continue
            ts = pd.to_datetime(iso, format="%Y-%m-%d", errors="coerce")
            if pd.notna(ts):
                mapping[val] = ts
        if not mapping:
            return pd.Series(pd.NaT, index=series.index, dtype="datetime64[ns]")
        mapped = series.map(mapping)
        return pd.to_datetime(mapped, errors="coerce").astype("datetime64[ns]")
    except TypeError:
        parsed = [_canonical_iso_date(v) for v in series.tolist()]
        return pd.to_datetime(
            pd.Series(parsed, index=series.index), format="%Y-%m-%d", errors="coerce"
        ).astype("datetime64[ns]")


def _compute_volatility_market_score(
    dates: pd.Series | np.ndarray,
    volatility20: pd.Series | np.ndarray,
    discontinuity: pd.Series | np.ndarray,
) -> np.ndarray:
    """Compute strictly PIT same-date defensive low-volatility scores in [-100, +100].

    Matches the M2b walk-forward promoted ``mv_low_vol_only`` factor formula:
    on each trading date, across all non-discontinuity rows with finite
    ``volatility20`` (requiring ``m >= 2``), assign 1-based ascending average-tie
    ranks (lowest volatility -> rank 1 -> +100.0; median -> 0.0; highest -> -100.0).
    Dates with fewer than 2 valid stocks or rows with non-finite/quarantined
    volatility stay NaN (never zero-filled).
    """
    vol20 = np.asarray(volatility20, dtype=np.float64)
    n_rows = int(vol20.size)
    out = np.full(n_rows, np.nan, dtype=np.float64)
    if n_rows < 2:
        return out
    disc = np.asarray(discontinuity, dtype=bool)
    dt_vals = _coerce_canonical_dates(dates).to_numpy(dtype="datetime64[ns]").view(np.int64)
    nat_sentinel = np.iinfo(np.int64).min
    valid_global = (~disc) & np.isfinite(vol20) & (dt_vals != nat_sentinel)
    if int(valid_global.sum()) < 2:
        return out

    valid_idx = np.flatnonzero(valid_global)
    valid_dates = dt_vals[valid_idx]
    valid_vols = vol20[valid_idx]
    order_d = np.argsort(valid_dates, kind="mergesort")
    sorted_dates = valid_dates[order_d]
    sorted_idx = valid_idx[order_d]
    sorted_vols = valid_vols[order_d]

    date_changed = np.empty(sorted_dates.size + 1, dtype=bool)
    date_changed[0] = True
    date_changed[-1] = True
    if sorted_dates.size > 1:
        date_changed[1:-1] = sorted_dates[1:] != sorted_dates[:-1]
    bounds = np.flatnonzero(date_changed)

    for s_i, e_i in zip(bounds[:-1], bounds[1:]):
        m_v = int(e_i - s_i)
        if m_v < 2:
            continue
        ok_rows = sorted_idx[s_i:e_i]
        vals = sorted_vols[s_i:e_i]
        ord_v = vals.argsort(kind="mergesort")
        sa = vals[ord_v]
        ranks = np.empty(m_v, dtype=np.float64)
        eq_adj = sa[1:] == sa[:-1]
        if not eq_adj.any():
            ranks[ord_v] = np.arange(1.0, m_v + 1.0, dtype=np.float64)
        else:
            diff = np.empty(m_v + 1, dtype=bool)
            diff[0] = True
            diff[m_v] = True
            diff[1:m_v] = ~eq_adj
            bnds = np.flatnonzero(diff)
            st_b = bnds[:-1]
            en_b = bnds[1:]
            avg_r = 0.5 * (st_b + en_b + 1.0)
            ranks[ord_v] = np.repeat(avg_r, en_b - st_b)
        out[ok_rows] = (1.0 - 2.0 * (ranks - 1.0) / float(m_v - 1)) * 100.0
    return out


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


def _scaled_market_view_component(value: Any, full_scale: float) -> float | None:
    number = _finite(value, 8)
    if number is None or full_scale <= 0:
        return None
    return max(-100.0, min(100.0, number / full_scale * 100.0))


def _research_quality(stock_history: pd.DataFrame) -> dict[str, Any]:
    """Describe whether the latest bar is safe for a current strategy view.

    The historical frame may still contain valid pre-suspension research.  This
    check is deliberately about the *current* decision: stale bars and a newly
    segmented price basis cannot emit a current signal or claim normal
    confidence while the raw chart remains available for audit.
    """

    if stock_history.empty:
        return {
            "status": "quarantined",
            "reason_codes": ["no_valid_research_bars"],
            "latest_bar_date": None,
            "latest_bar_lag_days": None,
            "effect": "excluded_from_returns_signals_backtest_labels_and_market_breadth",
        }
    history = (
        stock_history
        if stock_history["date"].is_monotonic_increasing
        else stock_history.sort_values("date")
    )

    latest = history.iloc[-1]
    reasons: list[str] = []
    lag_value = _finite(latest.get("research_latest_bar_lag_days"), 0)
    lag_days = int(lag_value) if lag_value is not None else 0
    if lag_days > RESEARCH_MAX_LATEST_BAR_LAG_DAYS:
        reasons.append("stale_latest_bar")

    segment_value = _finite(latest.get("research_segment_id"), 0)
    segment_id = int(segment_value) if segment_value is not None else 0
    position_value = _finite(latest.get("research_segment_position"), 0)
    segment_bars = int(position_value) + 1 if position_value is not None else len(history)
    if segment_id > 0 and segment_bars < RESEARCH_MIN_POST_DISCONTINUITY_BARS:
        reasons.append("post_discontinuity_history_insufficient")

    last_discontinuity: dict[str, Any] | None = None
    if "research_discontinuity" in history.columns:
        disc_mask = history["research_discontinuity"].fillna(False).to_numpy(dtype=bool)
        if disc_mask.any():
            last_disc_pos = int(np.flatnonzero(disc_mask)[-1])
            boundary = history.iloc[last_disc_pos]
            last_discontinuity = {
                "date": str(pd.Timestamp(boundary["date"]).date()),
                "gap_calendar_days": (
                    int(value)
                    if (value := _finite(boundary.get("research_gap_calendar_days"), 0)) is not None
                    else None
                ),
                "raw_return_pct": _finite(boundary.get("research_raw_return_pct"), 2),
            }
            if bool(latest.get("research_discontinuity", False)):
                reasons.append("price_or_session_discontinuity")

    return {
        "status": "quarantined" if reasons else "usable",
        "reason_codes": list(dict.fromkeys(reasons)),
        "latest_bar_date": str(pd.Timestamp(latest["date"]).date()),
        "latest_bar_lag_days": lag_days,
        "current_segment_bars": segment_bars,
        "minimum_post_discontinuity_bars": RESEARCH_MIN_POST_DISCONTINUITY_BARS,
        "last_discontinuity": last_discontinuity,
        "policy": {
            "max_latest_bar_lag_days": RESEARCH_MAX_LATEST_BAR_LAG_DAYS,
            "max_consecutive_gap_days": RESEARCH_MAX_CONSECUTIVE_GAP_DAYS,
            "max_abs_raw_return_pct": RESEARCH_MAX_ABS_RAW_RETURN_PCT,
        },
        "effect": "excluded_from_returns_signals_backtest_labels_and_market_breadth",
    }


def _market_view_conviction(absolute_score: float, *, quarantined: bool) -> str:
    if quarantined or not math.isfinite(absolute_score) or absolute_score < 15.0:
        return "low"
    if absolute_score < 35.0:
        return "medium"
    return "high"


def _market_view(stock_history: pd.DataFrame) -> dict[str, Any]:
    """Return a deterministic OHLCV inclination, independent of trade permission.

    Uses the walk-forward calibrated OHLCV factors (60% annual_high_proximity
    centered at 0.75 of 252-bar high, 40% downside semi-volatility cross-sectional
    rank, scaled to 0.54/0.36 of the 1.00 budget alongside the optional 0.10
    theme_opportunity overlay). Downside semi-volatility avoids penalizing upside
    breakout volatility as bearish. Renormalizes strictly over available
    positive-weight factors so missing factors never become zero scores. This is
    a directional view, not a probability, and never bypasses the walk-forward
    evidence gate.
    """
    if stock_history.empty:
        return {
            "stance": "bearish",
            "score": 0.0,
            "confidence": "low",
            "conviction": "low",
            "factor_scope": "ohlcv_trend_defense",
            "horizon_label": "5–20日量價防禦",
            "coverage_ratio": 0.0,
            "drivers": [],
            "tie_breaker": {"used": "non_positive_default", "value": None},
            "missing_factors": list(_MARKET_VIEW_WEIGHTS),
            "note": "directional_inclination_not_probability_or_execution_permission",
        }
    history = (
        stock_history
        if stock_history["date"].is_monotonic_increasing
        else stock_history.sort_values("date")
    )

    quality = _research_quality(history)
    quality_quarantined = quality["status"] != "usable"
    if "research_segment_id" in history.columns:
        latest_segment = history.iloc[-1].get("research_segment_id")
        seg_vals = history["research_segment_id"].to_numpy()
        if not (seg_vals == latest_segment).all():
            history = history.loc[seg_vals == latest_segment]

    latest = history.iloc[-1]
    drivers: list[dict[str, Any]] = []

    close = _finite(latest.get("close"), 8)
    close_raw = _finite_raw(latest.get("close"))
    annual_high252_raw = _finite_raw(latest.get("annual_high252"))
    if (
        not quality_quarantined
        and close_raw is not None
        and annual_high252_raw is not None
        and annual_high252_raw > 0.0
    ):
        ratio = close_raw / annual_high252_raw
        ahp_raw_score = max(
            -100.0,
            min(
                100.0,
                (ratio - ANNUAL_HIGH_PROXIMITY_CENTER) / ANNUAL_HIGH_PROXIMITY_HALF_WIDTH * 100.0,
            ),
        )
        drivers.append(
            {
                "id": "annual_high_proximity",
                "weight": _MARKET_VIEW_WEIGHTS["annual_high_proximity"],
                "score": _finite(ahp_raw_score, 2),
                "components": {
                    "close_to_annual_high252": _finite(ratio, 4),
                },
            }
        )

    vol_score_raw = _finite_raw(latest.get("volatility20_market_score"))
    if not quality_quarantined and vol_score_raw is not None:
        drivers.append(
            {
                "id": "volatility",
                "weight": _MARKET_VIEW_WEIGHTS["volatility"],
                "score": _finite(vol_score_raw, 2),
                "components": {
                    "downside_volatility20": _finite(latest.get("downside_volatility20"), 4),
                    "volatility20": _finite(latest.get("volatility20"), 4),
                    "volatility_basis": "downside_semi_volatility_20d",
                },
            }
        )

    if quality_quarantined:
        drivers.append(
            {
                "id": "data_quality",
                "weight": 0.0,
                "score": None,
                "state": "quarantined",
                **quality,
            }
        )

    scoring_drivers = [
        driver
        for driver in drivers
        if float(driver.get("weight") or 0.0) > 0 and _finite(driver.get("score"), 8) is not None
    ]
    available_weight = sum(float(driver["weight"]) for driver in scoring_drivers)
    weighted_score = (
        sum(float(driver["score"]) * float(driver["weight"]) for driver in scoring_drivers) / available_weight
        if available_weight > 0
        else 0.0
    )
    tie_breaker: dict[str, Any] = {"used": "weighted_factors", "value": _finite(weighted_score, 4)}
    if quality_quarantined:
        tie_breaker = {"used": "data_quality_fail_safe", "value": None}
        stance = "bearish"
    elif abs(weighted_score) <= 1e-12:
        tie_candidates = [
            ("return_20d_pct", _finite(latest.get("ret20_pct"), 8)),
            ("day_return_pct", _finite(latest.get("day_return_pct"), 8)),
        ]
        open_price = _finite(latest.get("open"), 8)
        intraday = (
            (close / open_price - 1.0) * 100.0
            if close is not None and open_price is not None and open_price > 0
            else None
        )
        tie_candidates.append(("intraday_return_pct", intraday))
        selected_tie = next(((key, value) for key, value in tie_candidates if value not in {None, 0.0}), None)
        if selected_tie:
            tie_breaker = {"used": selected_tie[0], "value": _finite(selected_tie[1], 4)}
            stance = "bullish" if float(selected_tie[1]) > 0 else "bearish"
        else:
            tie_breaker = {"used": "non_positive_default", "value": None}
            stance = "bearish"
    else:
        stance = "bullish" if weighted_score > 0 else "bearish"

    coverage_ratio = available_weight / sum(_MARKET_VIEW_WEIGHTS.values())
    absolute_score = abs(weighted_score)
    has_ahp = any(str(driver.get("id") or "") == "annual_high_proximity" for driver in scoring_drivers)
    if quality_quarantined:
        confidence = "low"
    elif has_ahp and coverage_ratio >= 0.50 and absolute_score >= 45.0:
        confidence = "high"
    elif coverage_ratio >= 0.30 and absolute_score >= 20.0:
        confidence = "medium"
    else:
        confidence = "low"
    conviction = _market_view_conviction(absolute_score, quarantined=quality_quarantined)
    available_ids = {str(driver["id"]) for driver in drivers}
    return {
        "stance": stance,
        "score": _finite(weighted_score, 2) or 0.0,
        "confidence": confidence,
        "conviction": conviction,
        "factor_scope": "ohlcv_trend_defense",
        "horizon_label": "5–20日量價防禦",
        "coverage_ratio": _finite(coverage_ratio, 2) or 0.0,
        "drivers": drivers,
        "tie_breaker": tie_breaker,
        "missing_factors": [factor for factor in _MARKET_VIEW_WEIGHTS if factor not in available_ids],
        "quality_status": quality["status"],
        "quality": quality,
        "note": "directional_inclination_not_probability_or_execution_permission",
    }


def _with_theme_opportunity(
    market_view: dict[str, Any],
    themes: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    """Add a small, current-context theme tilt without changing trade permission.

    This overlay is intentionally excluded from historical strategy masks and
    return labels.  A disclosed qualification/ramp story can improve today's
    opportunity view, but it is never represented as realized revenue or as a
    substitute for the walk-forward evidence gate.
    """

    status_scores = {
        "confirmed_product_exposure": 50.0,
        "company_disclosed": 45.0,
        "qualification_and_ramp_watch": 35.0,
        "market_narrative_watch": 20.0,
    }
    eligible: list[dict[str, Any]] = []
    for item in themes or []:
        if not isinstance(item, dict):
            continue
        # User-supplied bulk references are useful for discovery and the UI,
        # but they have not been checked stock by stock.  They must not alter
        # even the bounded current-view tilt until separately promoted.
        if str(item.get("source_kind") or "") == "user_supplied_offline_snapshot":
            continue
        status = str(item.get("status") or "")
        if status not in status_scores:
            continue
        confidence = _finite(item.get("confidence"), 4)
        confidence = max(0.0, min(1.0, confidence if confidence is not None else 0.5))
        eligible.append(
            {
                "name": str(item.get("name") or "題材觀察"),
                "status": status,
                "confidence": confidence,
                "score": status_scores[status] * confidence,
            }
        )
    if not eligible:
        return market_view

    quality_quarantined = market_view.get("quality_status") == "quarantined"
    drivers = [
        dict(driver)
        for driver in (market_view.get("drivers") or [])
        if str(driver.get("id") or "") != "theme_opportunity"
    ]
    theme_score = max(float(item["score"]) for item in eligible)
    drivers.append(
        {
            "id": "theme_opportunity",
            "weight": 0.0 if quality_quarantined else _MARKET_VIEW_WEIGHTS["theme_opportunity"],
            "score": _finite(theme_score, 2),
            "themes": eligible,
            "note": (
                "suppressed_by_data_quality_quarantine"
                if market_view.get("quality_status") == "quarantined"
                else "current_context_only_not_realized_revenue_or_backtest_evidence"
            ),
        }
    )
    available_weight = sum(float(driver.get("weight") or 0.0) for driver in drivers)
    # The base view already renormalizes whichever non-theme factors are
    # available. Blend the opportunity overlay at a fixed 10% so missing chip,
    # industry, or valuation data can never inflate a narrative into a larger
    # share of the directional score.
    base_score = float(market_view.get("score") or 0.0)
    weighted_score = base_score if quality_quarantined else base_score * 0.90 + theme_score * 0.10
    coverage_ratio = available_weight / sum(_MARKET_VIEW_WEIGHTS.values())
    absolute_score = abs(weighted_score)
    has_ahp = any(
        str(driver.get("id") or "") == "annual_high_proximity"
        and float(driver.get("weight") or 0.0) > 0.0
        for driver in drivers
    )
    confidence = (
        "low"
        if quality_quarantined
        else "high"
        if has_ahp and coverage_ratio >= 0.60 and absolute_score >= 45.0
        else "medium"
        if coverage_ratio >= 0.40 and absolute_score >= 20.0
        else "low"
    )
    conviction = _market_view_conviction(absolute_score, quarantined=quality_quarantined)
    available_ids = {str(driver.get("id") or "") for driver in drivers}
    if quality_quarantined:
        next_tie_breaker = market_view.get("tie_breaker") or {
            "used": "data_quality_fail_safe",
            "value": None,
        }
    else:
        next_tie_breaker = {"used": "weighted_factors", "value": _finite(weighted_score, 4)}
    return {
        **market_view,
        "stance": (
            str(market_view.get("stance") or "bearish")
            if quality_quarantined
            else "bullish" if weighted_score > 0 else "bearish"
        ),
        "score": _finite(weighted_score, 2) or 0.0,
        "confidence": confidence,
        "conviction": conviction,
        "factor_scope": str(market_view.get("factor_scope") or "ohlcv_trend_defense"),
        "horizon_label": str(market_view.get("horizon_label") or "5–20日量價防禦"),
        "coverage_ratio": _finite(coverage_ratio, 2) or 0.0,
        "drivers": drivers,
        "tie_breaker": next_tie_breaker,
        "missing_factors": [factor for factor in _MARKET_VIEW_WEIGHTS if factor not in available_ids],
        "theme_policy": "opportunity_tilt_only; not realized revenue; never bypasses evidence gate",
    }


def _rolling(grouped: Any, column: str, window: int, min_periods: int | None = None, op: str = "mean") -> pd.Series:
    minimum = min_periods if min_periods is not None else window
    rolled = getattr(grouped[column].rolling(window, min_periods=minimum), op)()
    return rolled.droplevel(list(range(rolled.index.nlevels - 1)))


def _series_rolling(series: pd.Series, keys: Any, window: int, min_periods: int, op: str) -> pd.Series:
    rolled = getattr(series.groupby(keys, sort=False).rolling(window, min_periods=min_periods), op)()
    return rolled.droplevel(list(range(rolled.index.nlevels - 1)))


def _seg_shift(arr: np.ndarray, seg_key: np.ndarray, periods: int) -> np.ndarray:
    out = np.full(len(arr), np.nan, dtype=np.float64)
    if periods <= 0 or periods >= len(arr):
        return out
    same = seg_key[periods:] == seg_key[:-periods]
    out[periods:] = np.where(same, arr[:-periods], np.nan)
    return out


def build_kline_features(
    raw: pd.DataFrame,
    *,
    as_of: date | datetime | str | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Build trailing-only features and market regimes from raw OHLCV rows.

    Research calculations are segmented at long no-trade gaps or implausible
    raw price-basis jumps.  The input frame is copied and raw rows are retained;
    only research returns/rolling windows are prevented from crossing a
    quarantine boundary.
    """
    required = {"stock_id", "date", "open", "high", "low", "close", "volume"}
    missing = required - set(raw.columns)
    if missing:
        raise ValueError(f"missing kline columns: {sorted(missing)}")
    df = raw.copy()
    df["stock_id"] = df["stock_id"].astype(str)
    df["date"] = _coerce_canonical_dates(df["date"])
    for column in ["open", "high", "low", "close", "volume"]:
        df[column] = pd.to_numeric(df[column], errors="coerce")
    df = df.dropna(subset=["date", "open", "high", "low", "close", "volume"])
    ohlcv = df[["open", "high", "low", "close", "volume"]].to_numpy(dtype=np.float64)
    valid_mask = np.isfinite(ohlcv).all(axis=1) & (ohlcv > 0).all(axis=1)
    df = (
        df.loc[valid_mask]
        .sort_values(["stock_id", "date"], kind="mergesort")
        .drop_duplicates(subset=["stock_id", "date"], keep="last")
        .reset_index(drop=True)
    )
    if df.empty:
        empty_market = pd.DataFrame(
            columns=[
                "date",
                "breadth_above_ma20",
                "median_return_20d",
                "median_volatility_20d",
                "stock_count",
                "trend_regime",
                "vol_regime",
                "regime",
            ]
        )
        return df, empty_market

    n_rows = len(df)
    sids_arr = df["stock_id"].to_numpy()
    stock_changed = np.empty(n_rows, dtype=bool)
    stock_changed[0] = True
    if n_rows > 1:
        stock_changed[1:] = sids_arr[1:] != sids_arr[:-1]
    stock_key = np.cumsum(stock_changed, dtype=np.int32)

    close_arr = df["close"].to_numpy(dtype=np.float64)
    high_arr = df["high"].to_numpy(dtype=np.float64)
    low_arr = df["low"].to_numpy(dtype=np.float64)
    vol_arr = df["volume"].to_numpy(dtype=np.float64)
    dates_ns = df["date"].to_numpy(dtype="datetime64[ns]")

    raw_prev_close = _seg_shift(close_arr, stock_key, 1)
    gap_days = np.full(n_rows, np.nan, dtype=np.float64)
    if n_rows > 1:
        same_stock = ~stock_changed[1:]
        delta_days = (dates_ns[1:] - dates_ns[:-1]).astype("timedelta64[D]").astype(np.float64)
        gap_days[1:] = np.where(same_stock, delta_days, np.nan)
    has_prev_date = np.isfinite(gap_days)
    df["research_gap_calendar_days"] = gap_days.astype(np.float32)
    with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
        raw_ret_f64 = (close_arr / raw_prev_close - 1.0) * 100.0
        df["research_raw_return_pct"] = raw_ret_f64.astype(np.float32)
        disc_arr = has_prev_date & (
            (gap_days > RESEARCH_MAX_CONSECUTIVE_GAP_DAYS)
            | (np.abs(raw_ret_f64) > (RESEARCH_MAX_ABS_RAW_RETURN_PCT + 1e-9))
        )
    df["research_discontinuity"] = disc_arr

    stock_starts = np.flatnonzero(stock_changed)
    stock_ends = np.append(stock_starts[1:], n_rows)
    stock_lengths = stock_ends - stock_starts
    global_disc_csum = np.cumsum(disc_arr.astype(np.int32))
    stock_base_disc = np.where(stock_starts > 0, global_disc_csum[stock_starts - 1], 0)
    seg_id_arr = (global_disc_csum - np.repeat(stock_base_disc, stock_lengths)).astype(np.int16)
    df["research_segment_id"] = seg_id_arr

    seg_changed = stock_changed | disc_arr
    seg_key = np.cumsum(seg_changed, dtype=np.int32)
    seg_starts = np.flatnonzero(seg_changed)
    seg_ends = np.append(seg_starts[1:], n_rows)
    seg_pos = (np.arange(n_rows, dtype=np.int32) - np.repeat(seg_starts, seg_ends - seg_starts)).astype(np.int32)
    df["research_segment_position"] = seg_pos

    reference_date = pd.Timestamp(as_of) if as_of is not None else pd.Timestamp(df["date"].max())
    if reference_date.tzinfo is not None:
        reference_date = reference_date.tz_localize(None)
    reference_date = reference_date.normalize()
    latest_dates_per_row = np.repeat(dates_ns[stock_ends - 1], stock_lengths)
    lag_days = ((reference_date.to_datetime64() - latest_dates_per_row).astype("timedelta64[D]").astype(np.int64))
    lag_days = np.clip(lag_days, 0, None).astype(np.int32)
    df["research_latest_bar_lag_days"] = lag_days
    df["research_current_stale"] = lag_days > RESEARCH_MAX_LATEST_BAR_LAG_DAYS

    seg_key_series = pd.Series(seg_key, index=df.index)
    close_series = df["close"]
    high_series = df["high"]

    prev_close = _seg_shift(close_arr, seg_key, 1)
    df["prev_close"] = prev_close
    day_ret = (close_arr / prev_close - 1.0) * 100.0
    df["day_return_pct"] = day_ret

    # Fixed-window (min_periods == window) rolling stats on contiguous segments:
    # when seg_pos >= window - 1, all window elements belong strictly to the same segment.
    df["ma5"] = close_series.rolling(5, min_periods=5).mean().where(seg_pos >= 4)
    df["ma20"] = close_series.rolling(20, min_periods=20).mean().where(seg_pos >= 19)
    df["ma60"] = close_series.rolling(60, min_periods=60).mean().where(seg_pos >= 59)
    df["ma120"] = close_series.rolling(120, min_periods=120).mean().where(seg_pos >= 119)
    # Keep float64 precision so ma120 > ma120_20d_ago and close / annual_high252 <= 1.0 are exact.
    df["ma120_20d_ago"] = _seg_shift(df["ma120"].to_numpy(dtype=np.float64), seg_key, 20)
    # The current bar is known at the signal close; require a full uninterrupted
    # 252-observation anchor, never a short-history/new-listing approximation.
    df["annual_high252"] = high_series.rolling(252, min_periods=252).max().where(seg_pos >= 251)

    ma20_arr = df["ma20"].to_numpy(dtype=np.float64)
    previous_ma20 = _seg_shift(ma20_arr, seg_key, 1)
    df["ma20_slope_pct"] = (ma20_arr / previous_ma20 - 1.0) * 100.0
    ma20_gap = (close_arr / ma20_arr - 1.0) * 100.0
    df["ma20_gap_pct"] = ma20_gap
    df["ret5_pct"] = (close_arr / _seg_shift(close_arr, seg_key, 5) - 1.0) * 100.0
    df["ret20_pct"] = (close_arr / _seg_shift(close_arr, seg_key, 20) - 1.0) * 100.0
    df["ret60_pct"] = (close_arr / _seg_shift(close_arr, seg_key, 60) - 1.0) * 100.0
    df["ret126_pct"] = (close_arr / _seg_shift(close_arr, seg_key, 126) - 1.0) * 100.0

    pos_months = np.zeros(n_rows, dtype=np.float64)
    all_months_valid = np.ones(n_rows, dtype=bool)
    prev_month_close = close_arr
    for month in range(1, 7):
        older_close = _seg_shift(close_arr, seg_key, 21 * month)
        month_ret = prev_month_close / older_close - 1.0
        valid_month = np.isfinite(month_ret)
        all_months_valid &= valid_month
        pos_months += (month_ret > 0.0) & valid_month
        prev_month_close = older_close
    df["positive_months_6"] = np.where(all_months_valid, pos_months, np.nan)
    df["ret126_market_pct"] = df.groupby("date")["ret126_pct"].rank(pct=True, method="average")

    shifted_high = pd.Series(_seg_shift(high_arr, seg_key, 1), index=df.index)
    shifted_low = pd.Series(_seg_shift(low_arr, seg_key, 1), index=df.index)
    shifted_vol = pd.Series(_seg_shift(vol_arr, seg_key, 1), index=df.index)
    df["prior20_high"] = shifted_high.rolling(20, min_periods=20).max().where(seg_pos >= 20)
    df["prior60_high"] = shifted_high.rolling(60, min_periods=60).max().where(seg_pos >= 60)
    df["prior20_low"] = shifted_low.rolling(20, min_periods=20).min().where(seg_pos >= 20)
    df["avg20_volume"] = _series_rolling(shifted_vol, seg_key_series, 20, 15, "mean")
    df["volume_ratio"] = df["volume"] / df["avg20_volume"].replace(0, np.nan)

    with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
        traded_value_million = close_arr * (vol_arr / 1000.0)
        shifted_traded_value = pd.Series(_seg_shift(traded_value_million, seg_key, 1), index=df.index)
        df["median20_traded_value_million"] = _series_rolling(shifted_traded_value, seg_key_series, 20, 15, "median")

        signed_volume = pd.Series(np.sign(day_ret) * vol_arr, index=df.index)
        signed_sum20 = _series_rolling(signed_volume, seg_key_series, 20, 15, "sum")
        volume_sum20 = _series_rolling(df["volume"], seg_key_series, 20, 15, "sum")
        df["signed_volume20"] = signed_sum20 / volume_sum20.replace(0, np.nan)

    std20 = close_series.rolling(20, min_periods=20).std().where(seg_pos >= 19)
    df["boll_upper"] = df["ma20"] + std20 * 2.0
    df["boll_lower"] = df["ma20"] - std20 * 2.0
    df["boll_width_pct"] = (df["boll_upper"] - df["boll_lower"]) / df["ma20"] * 100.0
    df["prev_boll_width_pct"] = _seg_shift(df["boll_width_pct"].to_numpy(dtype=np.float64), seg_key, 1)

    tr_hl = np.abs(high_arr - low_arr)
    tr_hc = np.abs(high_arr - prev_close)
    tr_lc = np.abs(low_arr - prev_close)
    true_range = pd.Series(np.fmax(tr_hl, np.fmax(tr_hc, tr_lc)), index=df.index)
    df["atr14"] = _series_rolling(true_range, seg_key_series, 14, 10, "mean")
    df["volatility20"] = _series_rolling(df["day_return_pct"], seg_key_series, 20, 15, "std")
    with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
        neg_day_ret = np.where(np.isfinite(day_ret), np.minimum(0.0, day_ret), np.nan)
        neg_sq_series = pd.Series(neg_day_ret * neg_day_ret, index=df.index)
        downside_var20 = _series_rolling(neg_sq_series, seg_key_series, 20, 15, "mean")
        df["downside_volatility20"] = np.sqrt(np.maximum(0.0, downside_var20))
    df["volatility20_market_score"] = _compute_volatility_market_score(
        df["date"],
        df["downside_volatility20"],
        disc_arr,
    )

    shifted_ma_gap = pd.Series(_seg_shift(ma20_gap, seg_key, 1), index=df.index)
    rolled_q10 = shifted_ma_gap.groupby(seg_key_series, sort=False).rolling(252, min_periods=120).quantile(0.10)
    df["ma_gap_q10"] = rolled_q10.droplevel(list(range(rolled_q10.index.nlevels - 1)))

    market_valid = (~disc_arr) & df["ma20"].notna().to_numpy() & df["ret20_pct"].notna().to_numpy()
    market_src = pd.DataFrame(
        {
            "date": df["date"].to_numpy()[market_valid],
            "above_ma20": (ma20_gap[market_valid] > 0.0).astype(np.float64),
            "ret20_pct": df["ret20_pct"].to_numpy()[market_valid],
            "volatility20": df["volatility20"].to_numpy()[market_valid],
            "stock_id": sids_arr[market_valid],
        }
    )
    market = (
        market_src.groupby("date", sort=True)
        .agg(
            breadth_above_ma20=("above_ma20", "mean"),
            median_return_20d=("ret20_pct", "median"),
            median_volatility_20d=("volatility20", "median"),
            stock_count=("stock_id", "nunique"),
        )
        .reset_index()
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
    market_indexed = market.set_index("date")
    df["regime"] = df["date"].map(market_indexed["regime"])
    df["trend_regime"] = df["date"].map(market_indexed["trend_regime"])
    df["breadth_above_ma20"] = df["date"].map(market_indexed["breadth_above_ma20"])
    return df, market


def strategy_masks(features: pd.DataFrame) -> dict[str, pd.Series]:
    """Return source and optimized variants without using future observations."""
    research_eligible = (
        ~features["research_discontinuity"].fillna(False).astype(bool)
        if "research_discontinuity" in features.columns
        else pd.Series(True, index=features.index)
    )
    liquid = (features["volume"].fillna(0) >= 500) & research_eligible
    research_liquid = liquid & (features["median20_traded_value_million"] >= 20.0)
    breakout = (
        liquid
        & (features["close"] >= features["prior60_high"] * 0.995)
        & (features["volume_ratio"] >= 1.20)
        & (features["ma20_slope_pct"] > 0)
        & (features["close"] > features["ma20"])
    )
    breakout_no_chase_mask = (
        breakout
        & features["day_return_pct"].between(0.0, 5.0)
        & (features["ma20_gap_pct"] <= 10.0)
        & (features["trend_regime"] != "bear")
    )
    breakout_trend_mask = (
        breakout
        & (features["median20_traded_value_million"] >= 20.0)
        & (features["close"] > features["ma60"])
        & (features["ma20"] > features["ma60"])
        & (features["trend_regime"] != "bear")
    )
    boll = (
        liquid
        & (features["prev_boll_width_pct"] < 5.0)
        & (features["close"] > features["boll_upper"])
        & (features["ma20_slope_pct"] >= 0.40)
    )
    boll_confirmed = (
        research_liquid
        & (features["prev_boll_width_pct"] < 10.0)
        & (features["close"] > features["boll_upper"])
        & (features["ma20_slope_pct"] > 0.0)
        & (features["close"] > features["ma60"])
        & (features["ma20"] > features["ma60"])
        & features["volume_ratio"].between(1.20, 3.50)
        & features["day_return_pct"].between(0.5, 5.5)
        & (features["trend_regime"] != "bear")
    )
    pullback = (
        liquid
        & (features["ma20"] > features["ma60"])
        & (features["ma20_slope_pct"] > 0)
        & features["ma20_gap_pct"].between(-2.0, 3.0)
        & (features["volume_ratio"] <= 1.20)
        & (features["ret20_pct"] > 3.0)
    )
    pullback_hold20 = (
        pullback
        & (features["ma60"] > features["ma120"])
        & (features["median20_traded_value_million"] >= 20.0)
        & (features["signed_volume20"] > 0.0)
        & (features["close"] >= features["open"])
        & (features["trend_regime"] != "bear")
    )
    floor = (
        liquid
        & (features["ma_gap_q10"].notna())
        & (features["ma20_gap_pct"] <= features["ma_gap_q10"])
        & (features["volume_ratio"] >= 2.0)
        & (features["day_return_pct"] < 0)
    )
    floor_regime_mask = (
        floor
        & (features["trend_regime"].isin(["bear", "range"]))
        & (features["close"] > features["prior20_low"] * 0.92)
    )
    distribution = (
        liquid
        & (features["ret5_pct"] >= 10.0)
        & (features["volume_ratio"] >= 1.50)
        & (features["close"] < features["open"])
    )
    persistent_momentum = (
        liquid
        & (features["positive_months_6"] >= 5)
        & (features["ret126_market_pct"] >= 0.80)
        & (features["close"] > features["ma60"])
        & (features["median20_traded_value_million"] >= 20.0)
    )
    persistent_momentum_regime_mask = (
        persistent_momentum
        & (features["trend_regime"] != "bear")
        & (features["ret126_market_pct"] >= 0.85)
        & features["day_return_pct"].between(-4.0, 5.0)
    )
    signed_volume_continuation = (
        liquid
        & (features["signed_volume20"] >= 0.25)
        & (features["ret20_pct"] >= 8.0)
        & (features["close"] > features["ma20"])
        & (features["ma20"] > features["ma60"])
    )
    signed_volume_confirmed_mask = (
        signed_volume_continuation
        & (features["signed_volume20"] >= 0.30)
        & (features["trend_regime"] != "bear")
        & features["day_return_pct"].between(-3.0, 5.0)
        & features["volume_ratio"].between(0.60, 3.0)
    )
    trend_reversion = (
        research_liquid
        & (features["close"] > features["ma120"])
        & (features["ma60"] > features["ma120"])
        & (features["ma120"] > features["ma120_20d_ago"])
        & features["ret5_pct"].between(-10.0, -3.0)
    )
    annual_proximity = features["close"] / features["annual_high252"].replace(0, np.nan)
    annual_high = (
        research_liquid
        & (features["close"] > features["ma60"])
        & (features["ma60"] > features["ma120"])
        & annual_proximity.between(0.95, 1.0)
    )
    return {
        "breakout_base": breakout,
        "breakout_no_chase": breakout_no_chase_mask,
        "breakout_hold20": breakout_no_chase_mask,
        "breakout_trend_hold20": breakout_trend_mask,
        "boll_squeeze_base": boll,
        "boll_squeeze_confirmed": boll_confirmed,
        "boll_squeeze_hold20": boll_confirmed,
        "ma20_pullback_base": pullback,
        "ma20_pullback_confirmed": pullback
        & features["volume_ratio"].between(0.40, 1.0)
        & (features["day_return_pct"] > -4.0)
        & (features["trend_regime"] != "bear"),
        "ma20_pullback_hold20": pullback_hold20,
        "floor_reversal_base": floor,
        "floor_reversal_regime": floor_regime_mask,
        "floor_reversal_hold20": floor,
        "distribution_warning_base": distribution,
        "distribution_warning_confirmed": distribution
        & ((features["close"] < features["ma5"]) | (features["trend_regime"] != "bull")),
        "distribution_warning_short3d": distribution & (features["median20_traded_value_million"] >= 20.0),
        "persistent_momentum_base": persistent_momentum,
        "persistent_momentum_regime": persistent_momentum_regime_mask,
        "persistent_momentum_hold20": persistent_momentum,
        "persistent_momentum_regime_hold20": persistent_momentum_regime_mask,
        "signed_volume_base": signed_volume_continuation,
        "signed_volume_confirmed": signed_volume_confirmed_mask,
        "signed_volume_hold20": signed_volume_continuation,
        "signed_volume_confirmed_hold20": signed_volume_continuation
        & (features["signed_volume20"] >= 0.30)
        & (features["trend_regime"] != "bear")
        & (features["median20_traded_value_million"] >= 20.0),
        "trend_filtered_reversion_base": trend_reversion,
        "trend_filtered_reversion_deep": trend_reversion & (features["ret5_pct"] <= -5.0),
        "annual_high_proximity_base": annual_high,
        "annual_high_proximity_tight": annual_high & (annual_proximity >= 0.98),
    }


def _net_long_return(entry_open: float, exit_price: float) -> float:
    if (
        not isinstance(entry_open, (int, float))
        or not isinstance(exit_price, (int, float))
        or isinstance(entry_open, bool)
        or isinstance(exit_price, bool)
        or not math.isfinite(entry_open)
        or not math.isfinite(exit_price)
        or entry_open <= 0.0
        or exit_price <= 0.0
    ):
        return float("nan")
    slippage = SLIPPAGE_BPS_PER_SIDE / 10000.0
    ratio = exit_price / entry_open
    if not math.isfinite(ratio):
        return float("nan")
    slip_factor = (1.0 - slippage) / (1.0 + slippage)
    net = (ratio * slip_factor - 1.0) * 100.0 - ROUND_TRIP_COST_PCT
    return net if math.isfinite(net) else float("nan")


def _managed_exit(
    bars: pd.DataFrame,
    entry_open: float,
    definition: StrategyDefinition,
) -> tuple[float, str, str, float, float]:
    """Conservative, predeclared exit simulation for one long trade.

    Trailing stops activate only after +8% MFE and take effect starting on the
    *next* trading bar (never on the same bar whose high raised the peak),
    preventing impossible intraday high-before-low phantom stop-outs.
    """
    stop = entry_open * (1.0 - definition.stop_pct / 100.0)
    uses_bracket = definition.exit_policy == "bracket_trailing"
    target = (
        entry_open * (1.0 + definition.target_pct / 100.0)
        if uses_bracket and definition.target_pct > 0
        else None
    )
    peak = entry_open
    trailing_trigger = entry_open * 1.08
    trailing_floor = entry_open * 1.01
    trailing_active = False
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
        if target is not None and low <= stop and high >= target:
            exit_price, reason = stop, "stop_first_same_bar"
            exit_date = str(pd.Timestamp(bar["date"]).date())
            break
        if low <= stop:
            exit_price = stop
            reason = "trailing_stop" if trailing_active else "risk_stop"
            exit_date = str(pd.Timestamp(bar["date"]).date())
            break
        if target is not None and high >= target:
            exit_price, reason = target, "target"
            exit_date = str(pd.Timestamp(bar["date"]).date())
            break
        # Update peak and tighten trailing stop at end-of-bar (active from next bar).
        peak = max(peak, high)
        if uses_bracket and peak >= trailing_trigger:
            trailing = max(trailing_floor, peak * 0.93)
            if trailing > stop:
                stop = trailing
                trailing_active = True
    mfe = (max(highs) / entry_open - 1.0) * 100.0 if highs else 0.0
    mae = (min(lows) / entry_open - 1.0) * 100.0 if lows else 0.0
    return exit_price, exit_date, reason, mfe, mae


def _managed_exit_arrays_core(
    opens: list[float],
    highs: list[float],
    lows: list[float],
    closes: list[float],
    date_strs: list[str],
    start: int,
    end: int,
    entry_open: float,
    definition: StrategyDefinition,
) -> tuple[float, str, str, float, float, int]:
    """Fast Python-list equivalent of _managed_exit returning holding_bars too."""
    stop = entry_open * (1.0 - definition.stop_pct / 100.0)
    uses_bracket = definition.exit_policy == "bracket_trailing"
    target = (
        entry_open * (1.0 + definition.target_pct / 100.0)
        if uses_bracket and definition.target_pct > 0
        else None
    )
    peak = entry_open
    trailing_trigger = entry_open * 1.08
    trailing_floor = entry_open * 1.01
    trailing_active = False
    exit_price = closes[end - 1]
    exit_date = date_strs[end - 1]
    reason = "time_stop"
    holding_bars = max(1, end - start)
    max_high = -math.inf
    min_low = math.inf
    seen = False
    for idx in range(start, end):
        open_ = opens[idx]
        high = highs[idx]
        low = lows[idx]
        if high > max_high:
            max_high = high
        if low < min_low:
            min_low = low
        seen = True
        if open_ <= stop:
            exit_price, reason = open_, "gap_stop"
            exit_date = date_strs[idx]
            holding_bars = idx - start + 1
            break
        if target is not None and low <= stop and high >= target:
            exit_price, reason = stop, "stop_first_same_bar"
            exit_date = date_strs[idx]
            holding_bars = idx - start + 1
            break
        if low <= stop:
            exit_price = stop
            reason = "trailing_stop" if trailing_active else "risk_stop"
            exit_date = date_strs[idx]
            holding_bars = idx - start + 1
            break
        if target is not None and high >= target:
            exit_price, reason = target, "target"
            exit_date = date_strs[idx]
            holding_bars = idx - start + 1
            break
        if high > peak:
            peak = high
        if uses_bracket and peak >= trailing_trigger:
            trailing = peak * 0.93
            if trailing < trailing_floor:
                trailing = trailing_floor
            if trailing > stop:
                stop = trailing
                trailing_active = True
    mfe = (max_high / entry_open - 1.0) * 100.0 if seen else 0.0
    mae = (min_low / entry_open - 1.0) * 100.0 if seen else 0.0
    return exit_price, exit_date, reason, mfe, mae, holding_bars


def _managed_exit_arrays(
    opens: list[float],
    highs: list[float],
    lows: list[float],
    closes: list[float],
    date_strs: list[str],
    start: int,
    end: int,
    entry_open: float,
    definition: StrategyDefinition,
) -> tuple[float, str, str, float, float]:
    """Fast Python-list equivalent of _managed_exit with identical conservative semantics."""
    exit_price, exit_date, reason, mfe, mae, _ = _managed_exit_arrays_core(
        opens, highs, lows, closes, date_strs, start, end, entry_open, definition
    )
    return exit_price, exit_date, reason, mfe, mae


def _dedupe_indices(indices: Iterable[int], cooldown: int) -> list[int]:
    selected: list[int] = []
    last = -10_000
    for idx in indices:
        if idx - last > cooldown:
            selected.append(int(idx))
            last = int(idx)
    return selected


def evaluate_strategy_records(
    features: pd.DataFrame,
    *,
    masks: dict[str, pd.Series] | None = None,
) -> tuple[pd.DataFrame, dict[str, int]]:
    resolved_masks = masks if masks is not None else strategy_masks(features)
    definition_map = {definition.id: definition for definition in STRATEGIES}
    skipped = {
        "insufficient_future": 0,
        "invalid_entry": 0,
        "limit_locked": 0,
        "research_quality_quarantine": 0,
    }
    if features.empty:
        return pd.DataFrame(), skipped

    max_horizon = max(HORIZONS)
    has_seg = "research_segment_id" in features.columns
    has_disc = "research_discontinuity" in features.columns
    has_regime = "regime" in features.columns

    # Align masks to features without sorting/copying when already sorted by (stock_id, date).
    sids_raw = features["stock_id"].astype(str).to_numpy()
    dates_raw = _coerce_canonical_dates(features["date"])
    if dates_raw.isna().any():
        valid_dates_mask = dates_raw.notna().to_numpy()
        if not valid_dates_mask.any():
            return pd.DataFrame(), skipped
        features = features.loc[valid_dates_mask]
        sids_raw = sids_raw[valid_dates_mask]
        dates_raw = dates_raw.loc[valid_dates_mask]
    dates_ns = dates_raw.to_numpy(dtype="datetime64[ns]")
    already_sorted = bool(
        len(sids_raw) <= 1
        or (
            (sids_raw[1:] > sids_raw[:-1])
            | ((sids_raw[1:] == sids_raw[:-1]) & (dates_ns[1:] >= dates_ns[:-1]))
        ).all()
    )
    mask_arrays = {
        strategy_id: (
            resolved_masks[strategy_id].reindex(features.index).fillna(False).to_numpy(dtype=bool)
            if strategy_id in resolved_masks
            else np.zeros(len(features), dtype=bool)
        )
        for strategy_id in definition_map
    }
    if already_sorted:
        sorted_features = features
        sids_arr = sids_raw
        dates_ts = dates_raw
    else:
        order_idx = np.lexsort((dates_ns, sids_raw))
        sorted_features = features.iloc[order_idx]
        sids_arr = sids_raw[order_idx]
        dates_ts = dates_raw.iloc[order_idx]
        mask_arrays = {sid: arr[order_idx] for sid, arr in mask_arrays.items()}

    unique_ts = pd.Index(dates_ts.unique())
    date_lookup = {ts: ts.strftime("%Y-%m-%d") for ts in unique_ts}
    date_strs_all = dates_ts.map(date_lookup).tolist()
    years_all = dates_ts.dt.year.to_numpy(dtype=np.int32).tolist()
    opens_all = pd.to_numeric(sorted_features["open"], errors="coerce").to_numpy(dtype=float).tolist()
    highs_all = pd.to_numeric(sorted_features["high"], errors="coerce").to_numpy(dtype=float).tolist()
    lows_all = pd.to_numeric(sorted_features["low"], errors="coerce").to_numpy(dtype=float).tolist()
    closes_all = pd.to_numeric(sorted_features["close"], errors="coerce").to_numpy(dtype=float).tolist()
    vols_all = pd.to_numeric(sorted_features["volume"], errors="coerce").fillna(0.0).to_numpy(dtype=float).tolist()
    segs_all = sorted_features["research_segment_id"].to_numpy().tolist() if has_seg else None
    discs_all = (
        sorted_features["research_discontinuity"].fillna(False).to_numpy(dtype=bool).tolist()
        if has_disc
        else None
    )
    regimes_all = (
        sorted_features["regime"].fillna("unknown").astype(str).tolist()
        if has_regime
        else None
    )

    # Columnar accumulators avoid per-trade dict allocation and DataFrame dict scanning.
    col_strategy_id: list[str] = []
    col_family: list[str] = []
    col_optimized: list[bool] = []
    col_direction: list[str] = []
    col_stock_id: list[str] = []
    col_signal_date: list[str] = []
    col_entry_date: list[str] = []
    col_exit_date: list[str] = []
    col_year: list[int] = []
    col_regime: list[str] = []
    col_return_pct: list[float] = []
    col_mfe_pct: list[float] = []
    col_mae_pct: list[float] = []
    col_exit_reason: list[str] = []
    col_holding_bars: list[int] = []
    col_horizon_ret: dict[int, list[float]] = {h: [] for h in HORIZONS}
    col_horizon_exit: dict[int, list[str]] = {h: [] for h in HORIZONS}

    n_total = len(sids_arr)
    boundaries = np.flatnonzero(sids_arr[1:] != sids_arr[:-1]) + 1
    slice_starts = np.concatenate(([0], boundaries)).tolist()
    slice_ends = np.concatenate((boundaries, [n_total])).tolist()

    slip_buy = 1.0 + SLIPPAGE_BPS_PER_SIDE / 10000.0
    slip_sell = 1.0 - SLIPPAGE_BPS_PER_SIDE / 10000.0
    slip_factor = slip_sell / slip_buy

    for g_start, g_end in zip(slice_starts, slice_ends):
        stock_id = str(sids_arr[g_start])
        g_len = g_end - g_start
        g_opens = opens_all[g_start:g_end]
        g_highs = highs_all[g_start:g_end]
        g_lows = lows_all[g_start:g_end]
        g_closes = closes_all[g_start:g_end]
        g_vols = vols_all[g_start:g_end]
        g_dates = date_strs_all[g_start:g_end]
        g_years = years_all[g_start:g_end]
        g_segs = segs_all[g_start:g_end] if segs_all is not None else None
        g_discs = discs_all[g_start:g_end] if discs_all is not None else None
        g_regimes = regimes_all[g_start:g_end] if regimes_all is not None else None

        for strategy_id, definition in definition_map.items():
            signal_positions = np.flatnonzero(mask_arrays[strategy_id][g_start:g_end])
            if not len(signal_positions):
                continue
            primary_horizon = definition.primary_horizon
            is_avoid = definition.direction == "avoid"
            is_long = definition.direction == "long"
            family = definition.family
            optimized = definition.optimized
            direction = definition.direction
            cooldown = definition.cooldown_days
            last_entered_idx = -10_000

            for raw_signal_idx in signal_positions:
                signal_idx = int(raw_signal_idx)
                if signal_idx - last_entered_idx <= cooldown:
                    continue
                entry_idx = signal_idx + 1
                if entry_idx >= g_len or signal_idx + max_horizon >= g_len:
                    skipped["insufficient_future"] += 1
                    continue
                if g_segs is not None:
                    signal_segment = g_segs[signal_idx]
                    window_end = signal_idx + max_horizon + 1
                    if g_segs[window_end - 1] != signal_segment:
                        skipped["research_quality_quarantine"] += 1
                        continue
                    if any(seg != signal_segment for seg in g_segs[signal_idx:window_end]):
                        skipped["research_quality_quarantine"] += 1
                        continue
                    if g_discs is not None and g_discs[signal_idx]:
                        skipped["research_quality_quarantine"] += 1
                        continue
                raw_entry_open = g_opens[entry_idx]
                if not math.isfinite(raw_entry_open) or raw_entry_open <= 0.0 or g_vols[entry_idx] <= 0.0:
                    skipped["invalid_entry"] += 1
                    continue
                entry_open = round(raw_entry_open, 8)
                if not math.isfinite(entry_open) or entry_open <= 0.0:
                    skipped["invalid_entry"] += 1
                    continue
                previous_close = g_closes[signal_idx]
                if is_long and math.isfinite(previous_close) and previous_close > 0.0 and g_highs[entry_idx] == g_lows[entry_idx]:
                    limit_thr = previous_close * 1.095
                    is_limit_up = (
                        entry_open >= limit_thr
                        if math.isfinite(limit_thr)
                        else (entry_open / previous_close) >= 1.095
                    )
                    if is_limit_up:
                        skipped["limit_locked"] += 1
                        continue

                # Consume cooldown only once a trade actually enters (never on skipped signals).
                last_entered_idx = signal_idx
                for horizon in HORIZONS:
                    h_idx = signal_idx + horizon
                    exit_close = g_closes[h_idx]
                    if is_avoid:
                        if math.isfinite(exit_close) and exit_close > 0.0:
                            raw_r = -((exit_close / entry_open - 1.0) * 100.0)
                            col_horizon_ret[horizon].append(raw_r if math.isfinite(raw_r) else float("nan"))
                        else:
                            col_horizon_ret[horizon].append(float("nan"))
                    else:
                        if math.isfinite(exit_close) and exit_close > 0.0:
                            ratio = exit_close / entry_open
                            if math.isfinite(ratio):
                                net_h = (ratio * slip_factor - 1.0) * 100.0 - ROUND_TRIP_COST_PCT
                                col_horizon_ret[horizon].append(net_h if math.isfinite(net_h) else float("nan"))
                            else:
                                col_horizon_ret[horizon].append(float("nan"))
                        else:
                            col_horizon_ret[horizon].append(float("nan"))
                    col_horizon_exit[horizon].append(g_dates[h_idx])

                prim_end = signal_idx + primary_horizon + 1
                if is_avoid:
                    prim_close = g_closes[prim_end - 1]
                    if math.isfinite(prim_close) and prim_close > 0.0:
                        forward_return = (prim_close / entry_open - 1.0) * 100.0
                        managed_return = -forward_return if math.isfinite(forward_return) else float("nan")
                    else:
                        managed_return = float("nan")
                    exit_date = g_dates[prim_end - 1]
                    exit_reason = "avoidance_horizon"
                    win_lows = [v for v in g_lows[entry_idx:prim_end] if math.isfinite(v) and v > 0.0]
                    win_highs = [v for v in g_highs[entry_idx:prim_end] if math.isfinite(v) and v > 0.0]
                    if win_lows:
                        raw_mfe = (1.0 - min(win_lows) / entry_open) * 100.0
                        mfe = raw_mfe if math.isfinite(raw_mfe) else float("nan")
                    else:
                        mfe = float("nan")
                    if win_highs:
                        raw_mae = (1.0 - max(win_highs) / entry_open) * 100.0
                        mae = raw_mae if math.isfinite(raw_mae) else float("nan")
                    else:
                        mae = float("nan")
                    holding_bars = primary_horizon
                else:
                    exit_price, exit_date, exit_reason, mfe, mae, holding_bars = _managed_exit_arrays_core(
                        g_opens,
                        g_highs,
                        g_lows,
                        g_closes,
                        g_dates,
                        entry_idx,
                        prim_end,
                        entry_open,
                        definition,
                    )
                    managed_return = _net_long_return(entry_open, exit_price)

                col_strategy_id.append(strategy_id)
                col_family.append(family)
                col_optimized.append(optimized)
                col_direction.append(direction)
                col_stock_id.append(stock_id)
                col_signal_date.append(g_dates[signal_idx])
                col_entry_date.append(g_dates[entry_idx])
                col_exit_date.append(exit_date)
                col_year.append(g_years[signal_idx])
                col_regime.append(g_regimes[signal_idx] if g_regimes is not None else "unknown")
                col_return_pct.append(managed_return)
                col_mfe_pct.append(mfe)
                col_mae_pct.append(mae)
                col_exit_reason.append(exit_reason)
                col_holding_bars.append(holding_bars)

    if not col_strategy_id:
        return pd.DataFrame(), skipped

    data: dict[str, Any] = {
        "strategy_id": col_strategy_id,
        "family": col_family,
        "optimized": col_optimized,
        "direction": col_direction,
        "stock_id": col_stock_id,
        "signal_date": col_signal_date,
        "entry_date": col_entry_date,
        "exit_date": col_exit_date,
        "year": col_year,
        "regime": col_regime,
        "return_pct": col_return_pct,
        "mfe_pct": col_mfe_pct,
        "mae_pct": col_mae_pct,
        "exit_reason": col_exit_reason,
        "holding_bars": col_holding_bars,
    }
    for horizon in HORIZONS:
        data[f"return_{horizon}d_pct"] = col_horizon_ret[horizon]
        data[f"exit_date_{horizon}d"] = col_horizon_exit[horizon]
    return pd.DataFrame(data), skipped


def wilson_interval(wins: int, total: int, z: float = 1.96) -> tuple[float | None, float | None]:
    if total <= 0:
        return None, None
    p = wins / total
    denominator = 1.0 + z * z / total
    centre = p + z * z / (2.0 * total)
    spread = z * math.sqrt((p * (1.0 - p) + z * z / (4.0 * total)) / total)
    return (centre - spread) / denominator, (centre + spread) / denominator


def _parse_horizon_days(return_column: str) -> float | None:
    if return_column.startswith("return_") and return_column.endswith("d_pct"):
        middle = return_column[len("return_"):-len("d_pct")]
        if middle.isdigit():
            val = int(middle)
            if val > 0:
                return float(val)
    return None


def _encode_sorted_date_column(series: pd.Series) -> np.ndarray:
    arr = series.to_numpy()
    codes = np.full(len(arr), -1, dtype=np.int32)
    valid = ~pd.isna(arr)
    if not valid.any():
        return codes
    d_valid = arr[valid]
    try:
        _, inv = np.unique(d_valid, return_inverse=True)
    except TypeError:
        parsed = _coerce_canonical_dates(d_valid)
        if parsed.notna().all():
            _, inv = np.unique(parsed.to_numpy(dtype="datetime64[ns]"), return_inverse=True)
        else:
            _, inv = np.unique(pd.Series(d_valid).astype(str).to_numpy(), return_inverse=True)
    codes[valid] = inv.astype(np.int32)
    return codes


def _attach_summary_codes(trades: pd.DataFrame) -> pd.DataFrame:
    """Attach chronological int32 date/year codes once on a shallow view for fast summarization."""
    if trades.empty or "_code_exit_date" in trades.columns:
        return trades
    encoded = trades.copy(deep=False)
    for col in ("exit_date", *(f"exit_date_{h}d" for h in HORIZONS)):
        if col in encoded.columns:
            encoded[f"_code_{col}"] = _encode_sorted_date_column(encoded[col])
    if "year" in encoded.columns:
        raw_years = pd.to_numeric(encoded["year"], errors="coerce").to_numpy(dtype=np.float64)
        yr_codes = np.full(len(raw_years), -1, dtype=np.int32)
        valid_yr = np.isfinite(raw_years)
        if valid_yr.any():
            yr_ints = raw_years[valid_yr].astype(np.int64)
            min_yr = int(yr_ints.min())
            max_yr = int(yr_ints.max())
            if max_yr - min_yr < 10_000:
                yr_codes[valid_yr] = (yr_ints - min_yr).astype(np.int32)
            else:
                _, inv = np.unique(yr_ints, return_inverse=True)
                yr_codes[valid_yr] = inv.astype(np.int32)
        encoded["_code_year"] = yr_codes
    return encoded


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
            "max_drawdown_method": "equal_weight_exit_cohort_curve",
            "sleeve_max_drawdown_pct": None,
            "sleeve_max_drawdown_method": "equal_notional_exit_cohort_sleeve",
            "avg_win_pct": None,
            "avg_loss_pct": None,
            "payoff_ratio": None,
            "daily_t_stat": None,
            "exit_day_count": 0,
            "avg_holding_days": None,
            "avg_mfe_pct": None,
            "avg_mae_pct": None,
            "stability_grade": "insufficient",
        }
    ret_series = pd.to_numeric(trades[return_column], errors="coerce")
    ret_all = ret_series.to_numpy(dtype=np.float64)
    valid_mask = np.isfinite(ret_all)
    n_valid = int(valid_mask.sum())
    if n_valid == 0:
        return summarize_trades(pd.DataFrame())
    returns = ret_all[valid_mask]

    def _safe_mean_np(arr: np.ndarray) -> float | None:
        if len(arr) == 0:
            return None
        with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
            val = float(arr.mean())
            if math.isfinite(val):
                return val
            val = float(np.sum(arr / float(len(arr))))
            return val if math.isfinite(val) else None

    def _safe_quantile_np(arr: np.ndarray, q: float) -> float | None:
        if len(arr) == 0:
            return None
        with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
            max_abs = float(np.max(np.abs(arr)))
            if max_abs > 1e150 and math.isfinite(max_abs):
                val = float(np.quantile(arr / max_abs, q)) * max_abs
            else:
                val = float(np.quantile(arr, q))
            return val if math.isfinite(val) else None

    def _safe_max_drawdown_pct(daily_ret_pct: np.ndarray) -> float | None:
        if len(daily_ret_pct) == 0:
            return None
        with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
            growth = np.maximum(0.0, 1.0 + daily_ret_pct / 100.0)
            equity = np.cumprod(growth)
            if np.all(np.isfinite(equity)):
                # Start high-water mark at initial capital (1.0) so first-period losses
                # and day-1 wipeouts are measured from 1.0 rather than equity[0].
                peaks = np.maximum(1.0, np.maximum.accumulate(equity))
                dd = np.where(peaks > 0.0, (equity / peaks - 1.0) * 100.0, np.nan)
                finite_dd = dd[np.isfinite(dd)]
                return float(finite_dd.min()) if len(finite_dd) else None
            if np.any(growth == 0.0):
                return -100.0
            if np.all(growth > 0.0):
                log_eq = np.cumsum(np.log(growth))
                if np.all(np.isfinite(log_eq)):
                    log_peaks = np.maximum(0.0, np.maximum.accumulate(log_eq))
                    dd = np.expm1(log_eq - log_peaks) * 100.0
                    finite_dd = dd[np.isfinite(dd)]
                    return float(finite_dd.min()) if len(finite_dd) else None
            return None

    def _petersen_t_stat(
        group_idx: np.ndarray,
        r_vec: np.ndarray,
        mean_val: float,
        n_groups_val: int,
        n_trades_val: float,
        *,
        minlength: int | None = None,
        nz_mask: np.ndarray | None = None,
    ) -> float | None:
        if n_groups_val < 2 or not math.isfinite(mean_val):
            return None
        with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
            scale = max(float(np.max(np.abs(r_vec))), abs(mean_val))
            if not math.isfinite(scale) or scale <= 0.0:
                return None
            weights = (r_vec / scale) - (mean_val / scale)
            if minlength is not None:
                cluster_sums_s = np.bincount(group_idx, weights=weights, minlength=minlength)
                if nz_mask is not None:
                    cluster_sums_s = cluster_sums_s[nz_mask]
            else:
                cluster_sums_s = np.bincount(group_idx, weights=weights)
            var_mean_s = (
                float(np.sum(cluster_sums_s * cluster_sums_s))
                * (n_groups_val / (n_groups_val - 1.0))
                / (n_trades_val * n_trades_val)
            )
            if math.isfinite(var_mean_s) and var_mean_s > 1e-24:
                cand_t = (mean_val / scale) / math.sqrt(var_mean_s)
                if math.isfinite(cand_t):
                    return cand_t
        return None

    avg_return_opt = _safe_mean_np(returns)
    avg_return = avg_return_opt if avg_return_opt is not None else 0.0

    pos_mask = returns > 0.0
    neg_mask = returns < 0.0
    wins = int(pos_mask.sum())
    lower, upper = wilson_interval(wins, n_valid)
    pos_vals = returns[pos_mask]
    neg_vals = returns[neg_mask]
    with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
        pf_scale = float(np.max(np.abs(returns)))
        if pf_scale > 0.0 and math.isfinite(pf_scale):
            positive_sum_s = float((pos_vals / pf_scale).sum()) if len(pos_vals) else 0.0
            negative_sum_s = abs(float((neg_vals / pf_scale).sum())) if len(neg_vals) else 0.0
        else:
            positive_sum_s = 0.0
            negative_sum_s = 0.0
    avg_win = _safe_mean_np(pos_vals) if len(pos_vals) else None
    avg_loss = _safe_mean_np(neg_vals) if len(neg_vals) else None
    with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
        payoff_ratio = (
            avg_win / abs(avg_loss)
            if avg_win is not None and avg_loss is not None and abs(avg_loss) > 0.0
            else None
        )
        if payoff_ratio is not None and not math.isfinite(payoff_ratio):
            payoff_ratio = None

    date_column = "exit_date"
    if return_column.startswith("return_") and return_column.endswith("_pct"):
        candidate = f"exit_date_{return_column[len('return_'):-len('_pct')]}"
        if candidate in trades.columns:
            date_column = candidate

    horizon_override = _parse_horizon_days(return_column)
    avg_holding_days: float | None = horizon_override
    if horizon_override is None and "holding_bars" in trades.columns:
        bars_arr = pd.to_numeric(trades["holding_bars"], errors="coerce").to_numpy(dtype=np.float64)[valid_mask]
        valid_bars = bars_arr[np.isfinite(bars_arr) & (bars_arr > 0.0)]
        if len(valid_bars):
            avg_holding_days = _safe_mean_np(valid_bars)
    sleeve_divisor = max(1.0, avg_holding_days) if avg_holding_days is not None else 1.0

    daily_vals = np.empty(0, dtype=np.float64)
    daily_sums = np.empty(0, dtype=np.float64)
    n_dated_trades = 0.0
    daily_t_stat: float | None = None
    code_col = f"_code_{date_column}"
    if code_col in trades.columns:
        raw_codes = trades[code_col].to_numpy(dtype=np.int32)[valid_mask]
        not_null_dates = raw_codes >= 0
        if not_null_dates.any():
            c_valid = raw_codes[not_null_dates]
            r_valid = returns[not_null_dates]
            n_dated_trades = float(len(r_valid))
            max_code = int(c_valid.max())
            with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
                r_scale = float(np.max(np.abs(r_valid)))
                use_scale = r_scale > 1e150 and math.isfinite(r_scale)
                w_r = (r_valid / r_scale) if use_scale else r_valid
                if max_code < 20_000:
                    raw_counts = np.bincount(c_valid, minlength=max_code + 1)
                    nz = raw_counts > 0
                    counts = raw_counts[nz]
                    sums_w = np.bincount(c_valid, weights=w_r, minlength=max_code + 1)[nz]
                    daily_vals = (sums_w / counts) * r_scale if use_scale else (sums_w / counts)
                    daily_sums = sums_w * r_scale if use_scale else sums_w
                    n_groups = int(len(counts))
                    daily_t_stat = _petersen_t_stat(
                        c_valid, r_valid, avg_return, n_groups, n_dated_trades,
                        minlength=max_code + 1, nz_mask=nz,
                    )
                else:
                    _, inv = np.unique(c_valid, return_inverse=True)
                    counts = np.bincount(inv)
                    sums_w = np.bincount(inv, weights=w_r)
                    daily_vals = (sums_w / counts) * r_scale if use_scale else (sums_w / counts)
                    daily_sums = sums_w * r_scale if use_scale else sums_w
                    n_groups = int(len(counts))
                    daily_t_stat = _petersen_t_stat(
                        inv, r_valid, avg_return, n_groups, n_dated_trades,
                    )
    elif date_column in trades.columns:
        raw_dates = trades[date_column].to_numpy()[valid_mask]
        not_null_dates = ~pd.isna(raw_dates)
        if not_null_dates.any():
            d_valid = raw_dates[not_null_dates]
            r_valid = returns[not_null_dates]
            n_dated_trades = float(len(r_valid))
            try:
                _, inv = np.unique(d_valid, return_inverse=True)
            except TypeError:
                parsed = _coerce_canonical_dates(d_valid)
                if parsed.notna().all():
                    _, inv = np.unique(parsed.to_numpy(dtype="datetime64[ns]"), return_inverse=True)
                else:
                    _, inv = np.unique(pd.Series(d_valid).astype(str).to_numpy(), return_inverse=True)
            with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
                r_scale = float(np.max(np.abs(r_valid)))
                use_scale = r_scale > 1e150 and math.isfinite(r_scale)
                w_r = (r_valid / r_scale) if use_scale else r_valid
                counts = np.bincount(inv)
                sums_w = np.bincount(inv, weights=w_r)
                daily_vals = (sums_w / counts) * r_scale if use_scale else (sums_w / counts)
                daily_sums = sums_w * r_scale if use_scale else sums_w
                # One-way exit-date cluster-robust t-stat (Petersen 2009):
                # numerator is trade-level avg_return so sign always matches expectancy.
                n_groups = int(len(counts))
                daily_t_stat = _petersen_t_stat(
                    inv, r_valid, avg_return, n_groups, n_dated_trades,
                )

    exit_day_count = int(len(daily_vals))
    if exit_day_count:
        max_drawdown = _safe_max_drawdown_pct(daily_vals)
        # Equal-trade-notional 1/(H * k_bar) daily sleeve curve eliminates
        # exit-day Simpson's Paradox: sum(sleeve_daily) == (G / H) * avg_return.
        k_bar = n_dated_trades / float(exit_day_count)
        with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
            sleeve_daily = daily_sums / (sleeve_divisor * k_bar)
        sleeve_max_drawdown = _safe_max_drawdown_pct(sleeve_daily)
    else:
        max_drawdown = None
        sleeve_max_drawdown = None

    years_tested = 0
    positive_years = 0
    if "_code_year" in trades.columns:
        raw_yc = trades["_code_year"].to_numpy(dtype=np.int32)[valid_mask]
        valid_yr = raw_yc >= 0
        if valid_yr.any():
            yc = raw_yc[valid_yr]
            r_yr = returns[valid_yr]
            with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
                yr_scale = float(np.max(np.abs(r_yr)))
                w_yr = (r_yr / yr_scale) if (yr_scale > 1e150 and math.isfinite(yr_scale)) else r_yr
                max_yc = int(yc.max())
                if max_yc < 10_000:
                    yr_counts_full = np.bincount(yc, minlength=max_yc + 1)
                    nz_y = yr_counts_full > 0
                    yr_means = np.bincount(yc, weights=w_yr, minlength=max_yc + 1)[nz_y] / yr_counts_full[nz_y]
                else:
                    _, yr_inv = np.unique(yc, return_inverse=True)
                    yr_means = np.bincount(yr_inv, weights=w_yr) / np.bincount(yr_inv)
            years_tested = int(len(yr_means))
            positive_years = int((yr_means > 0.0).sum())
    elif "year" in trades.columns:
        raw_years = pd.to_numeric(trades["year"], errors="coerce").to_numpy(dtype=np.float64)[valid_mask]
        valid_yr = np.isfinite(raw_years)
        if valid_yr.any():
            yr_ints = raw_years[valid_yr].astype(np.int64)
            r_yr = returns[valid_yr]
            with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
                yr_scale = float(np.max(np.abs(r_yr)))
                w_yr = (r_yr / yr_scale) if (yr_scale > 1e150 and math.isfinite(yr_scale)) else r_yr
                _, yr_inv = np.unique(yr_ints, return_inverse=True)
                yr_counts = np.bincount(yr_inv)
                yr_sums = np.bincount(yr_inv, weights=w_yr)
                yr_means = yr_sums / yr_counts
            years_tested = int(len(yr_means))
            positive_years = int((yr_means > 0.0).sum())

    with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
        profit_factor = positive_sum_s / negative_sum_s if negative_sum_s > 0.0 else None
        if profit_factor is not None and not math.isfinite(profit_factor):
            profit_factor = None
    effective_pf = (
        profit_factor
        if profit_factor is not None
        else (math.inf if positive_sum_s > 0.0 else 0.0)
    )
    if n_valid >= 100 and years_tested >= 3 and avg_return > 0 and effective_pf >= 1.15 and positive_years / years_tested >= 0.60:
        grade = "A"
    elif n_valid >= 50 and years_tested >= 2 and avg_return > 0 and effective_pf >= 1.0:
        grade = "B"
    elif n_valid >= 20:
        grade = "C"
    else:
        grade = "insufficient"

    avg_mfe = None
    if "mfe_pct" in trades.columns:
        mfe_arr = pd.to_numeric(trades["mfe_pct"], errors="coerce").to_numpy(dtype=np.float64)[valid_mask]
        mfe_valid = mfe_arr[np.isfinite(mfe_arr)]
        if len(mfe_valid):
            avg_mfe = _safe_mean_np(mfe_valid)
    avg_mae = None
    if "mae_pct" in trades.columns:
        mae_arr = pd.to_numeric(trades["mae_pct"], errors="coerce").to_numpy(dtype=np.float64)[valid_mask]
        mae_valid = mae_arr[np.isfinite(mae_arr)]
        if len(mae_valid):
            avg_mae = _safe_mean_np(mae_valid)

    return {
        "sample_count": n_valid,
        "status": "ready" if n_valid >= 30 else "insufficient",
        "win_count": wins,
        "win_rate_pct": _finite(wins / n_valid * 100.0, 2),
        "win_rate_ci95": [_finite(lower * 100.0 if lower is not None else None, 2), _finite(upper * 100.0 if upper is not None else None, 2)],
        "avg_return_pct": _finite(avg_return_opt, 3),
        "median_return_pct": _finite(_safe_quantile_np(returns, 0.50), 3),
        "p10_return_pct": _finite(_safe_quantile_np(returns, 0.10), 3),
        "worst_return_pct": _finite(float(returns.min()), 3),
        "profit_factor": _finite(profit_factor, 3),
        "max_drawdown_pct": _finite(max_drawdown, 3),
        "max_drawdown_method": "equal_weight_exit_cohort_curve",
        "sleeve_max_drawdown_pct": _finite(sleeve_max_drawdown, 3),
        "sleeve_max_drawdown_method": "equal_notional_exit_cohort_sleeve",
        "avg_win_pct": _finite(avg_win, 3),
        "avg_loss_pct": _finite(avg_loss, 3),
        "payoff_ratio": _finite(payoff_ratio, 3),
        "daily_t_stat": _finite(daily_t_stat, 3),
        "exit_day_count": exit_day_count,
        "avg_holding_days": _finite(avg_holding_days, 2),
        "avg_mfe_pct": _finite(avg_mfe, 3),
        "avg_mae_pct": _finite(avg_mae, 3),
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
    sample_count = int(metric.get("sample_count") or 0)
    if sample_count < 30:
        return -1e9
    raw_avg = metric.get("avg_return_pct")
    avg_return = -99.0 if raw_avg is None else float(raw_avg)
    raw_wr = metric.get("win_rate_pct")
    win_rate = 0.0 if raw_wr is None else float(raw_wr)
    raw_pf = metric.get("profit_factor")
    if raw_pf is not None:
        profit_factor = min(3.0, float(raw_pf))
    elif avg_return > 0 and win_rate >= 100.0:
        # All-winning sample (zero losing trades) has undefined PF=inf; cap bonus cleanly.
        profit_factor = 3.0
    else:
        profit_factor = 0.0
    # Prefer horizon-normalized sleeve drawdown over saturated cohort drawdown.
    raw_dd = metric.get("sleeve_max_drawdown_pct")
    if raw_dd is None:
        raw_dd = metric.get("max_drawdown_pct")
    drawdown = abs(0.0 if raw_dd is None else float(raw_dd))
    # Empirical-Bayes sample-size shrinkage damps noisy small-sample positive outliers.
    shrink = sample_count / (sample_count + 60.0)
    adj_avg = avg_return * shrink if avg_return > 0.0 else avg_return
    years_tested = int(metric.get("years_tested") or 0)
    positive_years = int(metric.get("positive_years") or 0)
    consistency_bonus = (
        (positive_years / years_tested - 0.5) * 0.6 * shrink
        if years_tested >= 2
        else 0.0
    )
    raw_t = metric.get("daily_t_stat")
    t_bonus = (
        max(-2.5, min(2.5, float(raw_t))) * 0.15 * shrink
        if raw_t is not None and math.isfinite(float(raw_t))
        else 0.0
    )
    return (
        adj_avg
        + (profit_factor - 1.0) * 0.6
        - drawdown * 0.008
        + consistency_bonus
        + t_bonus
    )


def _walk_forward_robustness(trades: pd.DataFrame, direction: str) -> dict[str, Any]:
    """Diagnostics on selected test folds only; never an extra selection pass.

    The stress is an explicit per-trade return haircut on top of all standard
    costs, not a claim that observed live slippage is known. Avoidance is not a
    short trade, so it must not receive fabricated trading costs.
    """
    values = pd.to_numeric(trades.get("return_pct", pd.Series(dtype=float)), errors="coerce")
    values = values.replace([np.inf, -np.inf], np.nan).dropna()
    yearly_vals: list[float] = []
    if not values.empty and "year" in trades.columns:
        years_series = trades.loc[values.index, "year"]
        for _, grp in values.groupby(years_series, sort=False):
            m_yr = _safe_mean_np(grp.to_numpy(dtype=np.float64))
            if m_yr is not None and math.isfinite(m_yr):
                yearly_vals.append(m_yr)
    with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
        if direction == "long" and not values.empty:
            stressed_arr = values.to_numpy(dtype=np.float64) - ADDITIONAL_STRESS_COST_PCT
            stressed_arr = stressed_arr[np.isfinite(stressed_arr)]
        else:
            stressed_arr = np.empty(0, dtype=np.float64)
        stressed_avg = _finite(_safe_mean_np(stressed_arr), 3) if len(stressed_arr) else None
        stressed_pf: float | None = None
        if len(stressed_arr):
            pos_vals = stressed_arr[stressed_arr > 0]
            neg_vals = stressed_arr[stressed_arr < 0]
            if len(neg_vals):
                pf_scale = float(np.max(np.abs(stressed_arr)))
                if pf_scale > 0.0 and math.isfinite(pf_scale):
                    pos_sum_s = float((pos_vals / pf_scale).sum()) if len(pos_vals) else 0.0
                    neg_sum_s = abs(float((neg_vals / pf_scale).sum()))
                    if neg_sum_s > 0.0 and math.isfinite(pos_sum_s) and math.isfinite(neg_sum_s):
                        stressed_pf = _finite(pos_sum_s / neg_sum_s, 3)
            stressed_wr = _finite(float((stressed_arr > 0).mean()) * 100.0, 2)
        else:
            stressed_wr = None
    if direction == "long":
        cost_stress_pass: bool | None = bool(
            len(stressed_arr) > 0
            and stressed_avg is not None
            and stressed_avg > 0
            and (
                (stressed_pf is not None and stressed_pf > 1.0)
                or (stressed_pf is None and stressed_wr is not None and stressed_wr >= 100.0)
            )
        )
    else:
        cost_stress_pass = None
    return {
        "scope": "selected_walk_forward_test_trades",
        "distinct_stocks": int(trades.loc[values.index, "stock_id"].nunique()) if len(values) else 0,
        "test_years": int(len(yearly_vals)),
        "positive_test_years": int(sum(1 for val in yearly_vals if val > 0.0)),
        "worst_test_year_return_pct": _finite(min(yearly_vals) if yearly_vals else None, 3),
        "additional_round_trip_cost_pct": ADDITIONAL_STRESS_COST_PCT if direction == "long" else None,
        "stress_method": "additional_net_return_haircut" if direction == "long" else "not_a_short_trade",
        "stressed_avg_return_pct": stressed_avg,
        "stressed_profit_factor": stressed_pf,
        "stressed_win_rate_pct": stressed_wr,
        "cost_stress_pass": cost_stress_pass,
    }


def _exit_breakdown(trades: pd.DataFrame) -> list[dict[str, Any]]:
    if trades.empty or "exit_reason" not in trades.columns or "return_pct" not in trades.columns:
        return []
    ret_arr = pd.to_numeric(trades["return_pct"], errors="coerce").to_numpy(dtype=np.float64)
    reason_arr = trades["exit_reason"].to_numpy()
    valid = np.isfinite(ret_arr) & (~pd.isna(reason_arr))
    if not valid.any():
        return []
    sub_reasons = pd.Series(reason_arr[valid]).astype(str)
    sub_ret = pd.Series(ret_arr[valid])
    total = int(len(sub_ret))
    rows: list[dict[str, Any]] = []
    for reason, group_ret in sub_ret.groupby(sub_reasons, sort=False):
        cnt = int(len(group_ret))
        rows.append(
            {
                "reason": str(reason),
                "count": cnt,
                "share_pct": _finite(cnt / total * 100.0, 2),
                "avg_return_pct": _finite(_safe_mean_np(group_ret.to_numpy(dtype=np.float64)), 3),
            }
        )
    rows.sort(key=lambda item: (-int(item["count"]), str(item["reason"])))
    return rows


def walk_forward_family(
    trades: pd.DataFrame,
    family: str,
    *,
    family_trades_override: pd.DataFrame | None = None,
) -> dict[str, Any]:
    family_trades = (
        family_trades_override
        if family_trades_override is not None
        else trades[trades["family"] == family]
    )
    if family_trades.empty:
        direction = next((item.direction for item in STRATEGIES if item.family == family), "long")
        empty_full_metric = summarize_trades(pd.DataFrame())
        empty_compact = _compact_metric(empty_full_metric)
        return {
            "family": family,
            "direction": direction,
            "status": "insufficient",
            "selection_rule": "expanding_window_select_then_test_next_calendar_year",
            "selections": [],
            "metrics": empty_full_metric,
            "robustness": _walk_forward_robustness(pd.DataFrame(), direction),
            "by_regime": [],
            "exit_breakdown": [],
            "horizons": {f"{horizon}d": dict(empty_compact) for horizon in HORIZONS},
        }
    family_trades = _attach_summary_codes(family_trades)
    direction = str(family_trades.iloc[0].get("direction") or "long")
    years = sorted(int(year) for year in family_trades["year"].dropna().unique())
    by_strategy: list[tuple[str, pd.DataFrame, np.ndarray, np.ndarray]] = []
    for strategy_id, group in family_trades.groupby("strategy_id", sort=False):
        obs_exit_ns = _coerce_canonical_dates(group["exit_date"]).to_numpy(dtype="datetime64[ns]")
        yr_vals = pd.to_numeric(group["year"], errors="coerce").to_numpy(dtype=np.float64)
        by_strategy.append((str(strategy_id), group, obs_exit_ns, yr_vals))
    by_strategy_map = {sid: (group, yr_vals) for sid, group, _, yr_vals in by_strategy}

    selections: list[dict[str, Any]] = []
    test_parts: list[pd.DataFrame] = []
    for test_year in years[1:]:
        # A trade is training evidence only after its exit is observable. A
        # late-December signal that exits in January must not influence the
        # variant selected at the start of that January test year.
        cutoff_ns = np.datetime64(pd.Timestamp(year=test_year, month=1, day=1).to_datetime64(), "ns")
        candidates = []
        for strategy_id, group, obs_exit_ns, _ in by_strategy:
            train_mask = (~np.isnat(obs_exit_ns)) & (obs_exit_ns < cutoff_ns)
            if int(train_mask.sum()) < 30:
                continue
            train_group = group.iloc[np.flatnonzero(train_mask)]
            metric = summarize_trades(train_group)
            candidates.append((strategy_id, _robust_selection_score(metric), metric))
        candidates.sort(key=lambda item: (-item[1], item[0]))
        if not candidates or candidates[0][1] <= -1e8:
            selections.append({"test_year": test_year, "selected_strategy_id": None, "reason": "training_sample_insufficient"})
            continue
        selected_id, score, training_metric = candidates[0]
        sel_group, sel_years = by_strategy_map[selected_id]
        test_idx = np.flatnonzero(sel_years == float(test_year))
        test = sel_group.iloc[test_idx] if len(test_idx) else sel_group.iloc[0:0]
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
    by_regime: list[dict[str, Any]] = []
    if not combined.empty and "regime" in combined.columns:
        for regime, group in combined.groupby("regime", sort=True):
            reg_metric = summarize_trades(group)
            by_regime.append(
                {
                    "regime": str(regime),
                    **_compact_metric(reg_metric),
                    "sleeve_max_drawdown_pct": reg_metric.get("sleeve_max_drawdown_pct"),
                    "payoff_ratio": reg_metric.get("payoff_ratio"),
                    "daily_t_stat": reg_metric.get("daily_t_stat"),
                }
            )
    return {
        "family": family,
        "direction": direction,
        "status": "ready" if int(metric.get("sample_count") or 0) >= 30 else "insufficient",
        "selection_rule": "expanding_window_select_then_test_next_calendar_year",
        "selections": selections,
        "metrics": metric,
        "robustness": _walk_forward_robustness(combined, direction),
        "by_regime": by_regime,
        "exit_breakdown": _exit_breakdown(combined),
        "horizons": {
            f"{horizon}d": _compact_metric(
                summarize_trades(combined, f"return_{horizon}d_pct")
            )
            for horizon in HORIZONS
        },
    }


def _variant_payload(
    trades: pd.DataFrame,
    definition: StrategyDefinition,
    as_of: date,
    *,
    subset_override: pd.DataFrame | None = None,
) -> dict[str, Any]:
    subset = (
        subset_override
        if subset_override is not None
        else trades[trades["strategy_id"] == definition.id]
    )
    subset = _attach_summary_codes(subset)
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
    recent = subset[subset["signal_date"] >= recent_cutoff] if not subset.empty else subset
    return {
        "id": definition.id,
        "family": definition.family,
        "label": definition.label,
        "direction": definition.direction,
        "optimized": definition.optimized,
        "description": definition.description,
        "source_urls": list(definition.source_urls),
        "primary_horizon_days": definition.primary_horizon,
        "exit_policy": definition.exit_policy,
        "stop_pct": definition.stop_pct,
        "emergency_stop_pct": (
            definition.stop_pct
            if definition.exit_policy == "time_or_emergency_stop"
            else None
        ),
        "fixed_target_pct": definition.target_pct or None,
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


def _stock_slices(features: pd.DataFrame) -> tuple[pd.DataFrame, np.ndarray, list[int], list[int]]:
    """Return a (stock_id, date)-sorted view with contiguous per-stock [start, end) slices."""
    if features.empty:
        return features, np.empty(0, dtype=object), [], []
    sids_raw = features["stock_id"].astype(str).to_numpy()
    dates_raw = _coerce_canonical_dates(features["date"])
    if dates_raw.isna().any():
        valid_dates_mask = dates_raw.notna().to_numpy()
        if not valid_dates_mask.any():
            return features.iloc[0:0], np.empty(0, dtype=object), [], []
        features = features.loc[valid_dates_mask]
        sids_raw = sids_raw[valid_dates_mask]
        dates_raw = dates_raw.loc[valid_dates_mask]
    dates_ns = dates_raw.to_numpy(dtype="datetime64[ns]")
    already_sorted = bool(
        len(sids_raw) <= 1
        or (
            (sids_raw[1:] > sids_raw[:-1])
            | ((sids_raw[1:] == sids_raw[:-1]) & (dates_ns[1:] >= dates_ns[:-1]))
        ).all()
    )
    if already_sorted:
        sorted_features = features
        sids_arr = sids_raw
    else:
        order_idx = np.lexsort((dates_ns, sids_raw))
        sorted_features = features.iloc[order_idx]
        sids_arr = sids_raw[order_idx]
    n_total = len(sids_arr)
    boundaries = np.flatnonzero(sids_arr[1:] != sids_arr[:-1]) + 1
    starts = np.concatenate(([0], boundaries)).tolist()
    ends = np.concatenate((boundaries, [n_total])).tolist()
    return sorted_features, sids_arr, starts, ends


def _tw_tick_size(price: float) -> float:
    """Official TWSE/TPEx price tick size grid (effective since 2015-06-01)."""
    if price < 10.0:
        return 0.01
    if price < 50.0:
        return 0.05
    if price < 100.0:
        return 0.10
    if price < 500.0:
        return 0.50
    if price < 1000.0:
        return 1.00
    return 5.00


def _floor_tw_tick(price: float) -> float | None:
    if not math.isfinite(price) or price <= 0.0:
        return None
    tick = _tw_tick_size(price)
    val = round(math.floor(price / tick + 1e-9) * tick, 2)
    return val if math.isfinite(val) and val > 0.0 else None


def _ceil_tw_tick(price: float) -> float | None:
    if not math.isfinite(price) or price <= 0.0:
        return None
    tick = _tw_tick_size(price)
    val = round(math.ceil(price / tick - 1e-9) * tick, 2)
    return val if math.isfinite(val) and val > 0.0 else None


def _net_long_return_with_buy_slippage(
    entry_price: float,
    exit_price: float,
    buy_slippage_bps: float,
) -> float:
    if (
        not math.isfinite(entry_price)
        or not math.isfinite(exit_price)
        or entry_price <= 0.0
        or exit_price <= 0.0
    ):
        return float("nan")
    slip_buy = 1.0 + buy_slippage_bps / 10000.0
    slip_sell = 1.0 - SLIPPAGE_BPS_PER_SIDE / 10000.0
    ratio = exit_price / entry_price
    if not math.isfinite(ratio):
        return float("nan")
    net = (ratio * (slip_sell / slip_buy) - 1.0) * 100.0 - ROUND_TRIP_COST_PCT
    return net if math.isfinite(net) else float("nan")


def _managed_exit_intraday_arrays_core(
    opens: list[float],
    highs: list[float],
    lows: list[float],
    closes: list[float],
    date_strs: list[str],
    start: int,
    end: int,
    entry_price: float,
    definition: StrategyDefinition,
    *,
    intraday_fill: bool,
) -> tuple[float, str, str, float, float, int]:
    """Conservative exit simulation for intraday-triggered conditional entries.

    When filled at the opening auction (`intraday_fill=False`), semantics match
    ``_managed_exit_arrays_core`` identically. When filled intraday on bar
    ``start``, risk stops are still enforced on bar ``start`` while profit
    targets and trailing-stop peak updates wait until ``start + 1`` so an
    earlier intraday high can never be credited as post-entry profit.
    """
    if not intraday_fill:
        return _managed_exit_arrays_core(
            opens, highs, lows, closes, date_strs, start, end, entry_price, definition
        )
    stop = entry_price * (1.0 - definition.stop_pct / 100.0)
    uses_bracket = definition.exit_policy == "bracket_trailing"
    target = (
        entry_price * (1.0 + definition.target_pct / 100.0)
        if uses_bracket and definition.target_pct > 0
        else None
    )
    peak = entry_price
    trailing_trigger = entry_price * 1.08
    trailing_floor = entry_price * 1.01
    trailing_active = False
    exit_price = closes[end - 1]
    exit_date = date_strs[end - 1]
    reason = "time_stop"
    holding_bars = max(1, end - start)
    max_high = -math.inf
    min_low = math.inf
    seen = False
    for idx in range(start, end):
        open_ = opens[idx]
        high = highs[idx]
        low = lows[idx]
        close_ = closes[idx]
        if idx == start:
            c_hi = entry_price if entry_price > close_ else close_
            if c_hi > max_high:
                max_high = c_hi
            if low < min_low:
                min_low = low
            seen = True
            if low <= stop:
                exit_price = stop
                reason = "risk_stop_fill_bar"
                exit_date = date_strs[idx]
                holding_bars = 1
                break
            if close_ > peak:
                peak = close_
            continue
        if high > max_high:
            max_high = high
        if low < min_low:
            min_low = low
        seen = True
        if open_ <= stop:
            exit_price, reason = open_, "gap_stop"
            exit_date = date_strs[idx]
            holding_bars = idx - start + 1
            break
        if target is not None and low <= stop and high >= target:
            exit_price, reason = stop, "stop_first_same_bar"
            exit_date = date_strs[idx]
            holding_bars = idx - start + 1
            break
        if low <= stop:
            exit_price = stop
            reason = "trailing_stop" if trailing_active else "risk_stop"
            exit_date = date_strs[idx]
            holding_bars = idx - start + 1
            break
        if target is not None and high >= target:
            exit_price, reason = target, "target"
            exit_date = date_strs[idx]
            holding_bars = idx - start + 1
            break
        if high > peak:
            peak = high
        if uses_bracket and peak >= trailing_trigger:
            trailing = peak * 0.93
            if trailing < trailing_floor:
                trailing = trailing_floor
            if trailing > stop:
                stop = trailing
                trailing_active = True
    mfe = (max_high / entry_price - 1.0) * 100.0 if seen else 0.0
    mae = (min_low / entry_price - 1.0) * 100.0 if seen else 0.0
    return exit_price, exit_date, reason, mfe, mae, holding_bars


def _empty_confirmation_order_family(family: str) -> dict[str, Any]:
    empty_metrics = summarize_trades(pd.DataFrame())
    gate = _family_evidence_gate({"status": "insufficient", "metrics": empty_metrics}, "long")
    return {
        "order_type": "buy_stop_limit",
        "version": CONFIRMATION_ORDER_VERSION,
        "family": family,
        "status": "insufficient",
        "trigger_pct": CONFIRMATION_ORDER_TRIGGER_PCT,
        "limit_cap_pct": CONFIRMATION_ORDER_LIMIT_CAP_PCT,
        "valid_sessions": CONFIRMATION_ORDER_VALID_SESSIONS,
        "buy_slippage_bps": CONFIRMATION_ORDER_BUY_SLIPPAGE_BPS,
        "stress_buy_slippage_bps": CONFIRMATION_ORDER_STRESS_BUY_SLIPPAGE_BPS,
        "evidence_gate": gate,
        "metrics": empty_metrics,
        "robustness": _walk_forward_robustness(pd.DataFrame(), "long"),
        "execution_stats": {
            "total_signals": 0,
            "filled_signals": 0,
            "unfilled_signals": 0,
            "fill_rate_pct": None,
            "open_fill_share_pct": None,
            "intraday_stop_share_pct": None,
            "intraday_cap_limit_share_pct": None,
            "ev_per_signal_pct": None,
            "baseline_open_avg_return_pct": None,
            "filled_signals_open_avg_pct": None,
            "missed_signals_open_avg_pct": None,
            "slip30_avg_return_pct": None,
            "slip30_profit_factor": None,
            "slip30_daily_t_stat": None,
        },
    }


def evaluate_confirmation_order_families(
    features: pd.DataFrame,
    masks: dict[str, pd.Series],
    family_payloads: dict[str, dict[str, Any]],
    evaluation_start_iso: str,
) -> dict[str, dict[str, Any]]:
    """Evaluate the predeclared next-day Buy-Stop-Limit (+1% to +3%) execution mode
    strictly out-of-sample on the exact walk-forward-selected variants of
    ``CONFIRMATION_ORDER_FAMILIES``.

    Zero re-fitting: uses each family's already-selected per-year walk-forward
    variants from ``family_payloads``, enforces official TWSE/TPEx tick grids,
    strict queue priority on intraday cap fills, conservative fill-bar
    stop-first exits, and 15 bps buy slippage (+30 bps stress diagnostic).
    """
    results: dict[str, dict[str, Any]] = {
        family: _empty_confirmation_order_family(family)
        for family in sorted(CONFIRMATION_ORDER_FAMILIES)
        if family in family_payloads
    }
    if features.empty or not results:
        return results

    def_by_id = {d.id: d for d in STRATEGIES}
    selected_by_family_year: dict[str, dict[int, str]] = {}
    needed_strategy_ids: set[str] = set()
    for family in results:
        sel_map: dict[int, str] = {}
        for fold in (family_payloads.get(family) or {}).get("selections") or []:
            yr = fold.get("test_year")
            sid = fold.get("selected_strategy_id")
            if yr is not None and sid in def_by_id:
                sel_map[int(yr)] = str(sid)
                needed_strategy_ids.add(str(sid))
        selected_by_family_year[family] = sel_map

    if not needed_strategy_ids:
        return results

    sorted_features, sids_arr, slice_starts, slice_ends = _stock_slices(features)
    if sorted_features.empty:
        return results

    dates_ts = _coerce_canonical_dates(sorted_features["date"])
    unique_ts = pd.Index(dates_ts.unique())
    date_lookup = {ts: ts.strftime("%Y-%m-%d") for ts in unique_ts}
    date_strs_all = dates_ts.map(date_lookup).tolist()
    years_all = dates_ts.dt.year.to_numpy(dtype=np.int32).tolist()
    opens_all = pd.to_numeric(sorted_features["open"], errors="coerce").to_numpy(dtype=float).tolist()
    highs_all = pd.to_numeric(sorted_features["high"], errors="coerce").to_numpy(dtype=float).tolist()
    lows_all = pd.to_numeric(sorted_features["low"], errors="coerce").to_numpy(dtype=float).tolist()
    closes_all = pd.to_numeric(sorted_features["close"], errors="coerce").to_numpy(dtype=float).tolist()
    vols_all = pd.to_numeric(sorted_features["volume"], errors="coerce").fillna(0.0).to_numpy(dtype=float).tolist()
    has_seg = "research_segment_id" in sorted_features.columns
    has_disc = "research_discontinuity" in sorted_features.columns
    segs_all = sorted_features["research_segment_id"].to_numpy().tolist() if has_seg else None
    discs_all = (
        sorted_features["research_discontinuity"].fillna(False).to_numpy(dtype=bool).tolist()
        if has_disc
        else None
    )

    mask_arrays = {
        strategy_id: (
            masks[strategy_id].reindex(sorted_features.index).fillna(False).to_numpy(dtype=bool)
            if strategy_id in masks
            else np.zeros(len(sorted_features), dtype=bool)
        )
        for strategy_id in needed_strategy_ids
    }

    max_horizon = max(HORIZONS)
    trigger_mult = 1.0 + CONFIRMATION_ORDER_TRIGGER_PCT / 100.0
    cap_mult = 1.0 + CONFIRMATION_ORDER_LIMIT_CAP_PCT / 100.0

    # Per-family accumulators for OOS trades and paired baseline-signal audit
    trade_cols: dict[str, dict[str, list[Any]]] = {
        family: {
            "stock_id": [],
            "strategy_id": [],
            "signal_date": [],
            "entry_date": [],
            "exit_date": [],
            "year": [],
            "return_pct": [],
            "return_slip30_pct": [],
            "mfe_pct": [],
            "mae_pct": [],
            "exit_reason": [],
            "holding_bars": [],
        }
        for family in results
    }
    audit_cols: dict[str, dict[str, list[Any]]] = {
        family: {
            "filled": [],
            "fill_mode": [],
            "open_cf_ret": [],
        }
        for family in results
    }

    strategies_by_family: dict[str, list[StrategyDefinition]] = {}
    for sid in sorted(needed_strategy_ids):
        d = def_by_id[sid]
        if d.family in results:
            strategies_by_family.setdefault(d.family, []).append(d)

    for g_start, g_end in zip(slice_starts, slice_ends):
        stock_id = str(sids_arr[g_start])
        g_len = g_end - g_start
        g_opens = opens_all[g_start:g_end]
        g_highs = highs_all[g_start:g_end]
        g_lows = lows_all[g_start:g_end]
        g_closes = closes_all[g_start:g_end]
        g_vols = vols_all[g_start:g_end]
        g_dates = date_strs_all[g_start:g_end]
        g_years = years_all[g_start:g_end]
        g_segs = segs_all[g_start:g_end] if segs_all is not None else None
        g_discs = discs_all[g_start:g_end] if discs_all is not None else None

        for family, fam_defs in strategies_by_family.items():
            sel_map = selected_by_family_year[family]
            tc = trade_cols[family]
            ac = audit_cols[family]
            for definition in fam_defs:
                strategy_id = definition.id
                signal_positions = np.flatnonzero(mask_arrays[strategy_id][g_start:g_end])
                if not len(signal_positions):
                    continue
                primary_horizon = definition.primary_horizon
                cooldown = definition.cooldown_days
                last_entered_idx = -10_000
                last_audit_idx = -10_000

                for raw_signal_idx in signal_positions:
                    signal_idx = int(raw_signal_idx)
                    sig_date = g_dates[signal_idx]
                    if sig_date < evaluation_start_iso:
                        continue
                    t1_idx = signal_idx + 1
                    if t1_idx >= g_len or signal_idx + max_horizon >= g_len:
                        continue
                    if g_segs is not None:
                        signal_segment = g_segs[signal_idx]
                        window_end = signal_idx + max_horizon + 1
                        if g_segs[window_end - 1] != signal_segment:
                            continue
                        if any(seg != signal_segment for seg in g_segs[signal_idx:window_end]):
                            continue
                        if g_discs is not None and g_discs[signal_idx]:
                            continue
                    raw_t1_open = g_opens[t1_idx]
                    if not math.isfinite(raw_t1_open) or raw_t1_open <= 0.0 or g_vols[t1_idx] <= 0.0:
                        continue
                    t1_open = round(raw_t1_open, 8)
                    sig_close = g_closes[signal_idx]
                    if not math.isfinite(sig_close) or sig_close <= 0.0:
                        continue
                    t1_high = g_highs[t1_idx]
                    t1_low = g_lows[t1_idx]
                    if t1_high == t1_low and t1_open >= sig_close * 1.095:
                        continue

                    in_cd = (signal_idx - last_entered_idx) <= cooldown
                    audit_eligible = (signal_idx - last_audit_idx) > cooldown
                    if audit_eligible:
                        last_audit_idx = signal_idx
                    if in_cd and not audit_eligible:
                        continue

                    trig = _ceil_tw_tick(sig_close * trigger_mult)
                    cap = _floor_tw_tick(sig_close * cap_mult)
                    filled = False
                    fill_price = float("nan")
                    fill_mode = "unfilled"
                    intraday_fill = False

                    if trig is not None and cap is not None and 0.0 < trig <= cap:
                        if trig <= t1_open <= cap:
                            filled = True
                            fill_price = t1_open
                            fill_mode = "open_fill"
                            intraday_fill = False
                        elif t1_open > cap:
                            if t1_low < cap:
                                filled = True
                                fill_price = round(cap, 8)
                                fill_mode = "intraday_cap_limit"
                                intraday_fill = True
                        elif t1_high > trig:
                            filled = True
                            fill_price = round(trig, 8)
                            fill_mode = "intraday_stop"
                            intraday_fill = True

                    sig_year = g_years[signal_idx]
                    is_selected_oos = sel_map.get(sig_year) == strategy_id

                    if filled and not in_cd:
                        last_entered_idx = signal_idx
                        if is_selected_oos:
                            prim_end = t1_idx + primary_horizon
                            exit_p, exit_d, exit_r, mfe, mae, h_bars = _managed_exit_intraday_arrays_core(
                                g_opens,
                                g_highs,
                                g_lows,
                                g_closes,
                                g_dates,
                                t1_idx,
                                prim_end,
                                fill_price,
                                definition,
                                intraday_fill=intraday_fill,
                            )
                            ret_std = _net_long_return_with_buy_slippage(
                                fill_price, exit_p, CONFIRMATION_ORDER_BUY_SLIPPAGE_BPS
                            )
                            ret_s30 = _net_long_return_with_buy_slippage(
                                fill_price, exit_p, CONFIRMATION_ORDER_STRESS_BUY_SLIPPAGE_BPS
                            )
                            tc["stock_id"].append(stock_id)
                            tc["strategy_id"].append(strategy_id)
                            tc["signal_date"].append(sig_date)
                            tc["entry_date"].append(g_dates[t1_idx])
                            tc["exit_date"].append(exit_d)
                            tc["year"].append(sig_year)
                            tc["return_pct"].append(ret_std)
                            tc["return_slip30_pct"].append(ret_s30)
                            tc["mfe_pct"].append(mfe)
                            tc["mae_pct"].append(mae)
                            tc["exit_reason"].append(exit_r)
                            tc["holding_bars"].append(h_bars)

                    if audit_eligible and is_selected_oos:
                        prim_end = t1_idx + primary_horizon
                        cf_exit_p, _, _, _, _, _ = _managed_exit_arrays_core(
                            g_opens,
                            g_highs,
                            g_lows,
                            g_closes,
                            g_dates,
                            t1_idx,
                            prim_end,
                            t1_open,
                            definition,
                        )
                        ac["filled"].append(filled)
                        ac["fill_mode"].append(fill_mode)
                        ac["open_cf_ret"].append(_net_long_return(t1_open, cf_exit_p))

    for family in results:
        tdf = pd.DataFrame(trade_cols[family])
        adf = pd.DataFrame(audit_cols[family])
        if not tdf.empty:
            tdf = _attach_summary_codes(tdf)
            metrics = summarize_trades(tdf, "return_pct")
            slip30_metrics = summarize_trades(tdf, "return_slip30_pct")
            robustness = _walk_forward_robustness(tdf, "long")
        else:
            metrics = summarize_trades(pd.DataFrame())
            slip30_metrics = metrics
            robustness = _walk_forward_robustness(pd.DataFrame(), "long")

        status = "ready" if int(metrics.get("sample_count") or 0) >= 30 else "insufficient"
        gate = _family_evidence_gate({"status": status, "metrics": metrics}, "long")

        total_sig = int(len(adf))
        if total_sig > 0:
            filled_mask = adf["filled"].to_numpy(dtype=bool)
            filled_n = int(filled_mask.sum())
            unfilled_n = total_sig - filled_n
            fill_rate = filled_n / total_sig
            cf_arr = pd.to_numeric(adf["open_cf_ret"], errors="coerce").to_numpy(dtype=np.float64)
            all_open_mean = _safe_mean_np(cf_arr[np.isfinite(cf_arr)])
            filled_cf = cf_arr[filled_mask]
            filled_cf = filled_cf[np.isfinite(filled_cf)]
            unfilled_cf = cf_arr[~filled_mask]
            unfilled_cf = unfilled_cf[np.isfinite(unfilled_cf)]
            filled_open_mean = _safe_mean_np(filled_cf) if len(filled_cf) else None
            unfilled_open_mean = _safe_mean_np(unfilled_cf) if len(unfilled_cf) else None
            modes = adf.loc[filled_mask, "fill_mode"] if filled_n > 0 else pd.Series(dtype=str)
            open_share = float((modes == "open_fill").mean()) * 100.0 if filled_n > 0 else None
            stop_share = float((modes == "intraday_stop").mean()) * 100.0 if filled_n > 0 else None
            cap_share = float((modes == "intraday_cap_limit").mean()) * 100.0 if filled_n > 0 else None
        else:
            filled_n = 0
            unfilled_n = 0
            fill_rate = 0.0
            all_open_mean = None
            filled_open_mean = None
            unfilled_open_mean = None
            open_share = None
            stop_share = None
            cap_share = None

        avg_ret = _finite(metrics.get("avg_return_pct"), 4)
        ev_per_sig = (
            _finite(fill_rate * avg_ret, 4)
            if (total_sig > 0 and avg_ret is not None)
            else None
        )
        results[family] = {
            "order_type": "buy_stop_limit",
            "version": CONFIRMATION_ORDER_VERSION,
            "family": family,
            "status": status,
            "trigger_pct": CONFIRMATION_ORDER_TRIGGER_PCT,
            "limit_cap_pct": CONFIRMATION_ORDER_LIMIT_CAP_PCT,
            "valid_sessions": CONFIRMATION_ORDER_VALID_SESSIONS,
            "buy_slippage_bps": CONFIRMATION_ORDER_BUY_SLIPPAGE_BPS,
            "stress_buy_slippage_bps": CONFIRMATION_ORDER_STRESS_BUY_SLIPPAGE_BPS,
            "evidence_gate": gate,
            "metrics": metrics,
            "robustness": robustness,
            "execution_stats": {
                "total_signals": total_sig,
                "filled_signals": filled_n,
                "unfilled_signals": unfilled_n,
                "fill_rate_pct": _finite(fill_rate * 100.0, 2) if total_sig > 0 else None,
                "open_fill_share_pct": _finite(open_share, 1),
                "intraday_stop_share_pct": _finite(stop_share, 1),
                "intraday_cap_limit_share_pct": _finite(cap_share, 1),
                "ev_per_signal_pct": ev_per_sig,
                "baseline_open_avg_return_pct": _finite(all_open_mean, 3),
                "filled_signals_open_avg_pct": _finite(filled_open_mean, 3),
                "missed_signals_open_avg_pct": _finite(unfilled_open_mean, 3),
                "slip30_avg_return_pct": _finite(slip30_metrics.get("avg_return_pct"), 3),
                "slip30_profit_factor": _finite(slip30_metrics.get("profit_factor"), 3),
                "slip30_daily_t_stat": _finite(slip30_metrics.get("daily_t_stat"), 3),
            },
        }
    return results


def build_confirmation_order_plan(
    *,
    close: float,
    definition: StrategyDefinition,
    family_confirmation: dict[str, Any] | None,
    parent_evidence_gate: dict[str, Any] | None,
    signal_age_bars: int,
) -> dict[str, Any] | None:
    """Construct a concrete next-day Buy-Stop-Limit (+1% to +3%) conditional order plan.

    Returns None unless the family is predeclared in ``CONFIRMATION_ORDER_FAMILIES``,
    the signal is fresh on ``as_of`` (``signal_age_bars == 0``), BOTH the parent
    family gate and the confirmation-order OOS gate pass, and valid TWSE/TPEx
    tick prices satisfy ``0 < trigger_price <= limit_cap_price``.
    """
    if definition.family not in CONFIRMATION_ORDER_FAMILIES:
        return None
    if definition.direction != "long" or signal_age_bars != 0:
        return None
    if not (parent_evidence_gate and parent_evidence_gate.get("actionable") is True):
        return None
    if not isinstance(family_confirmation, dict):
        return None
    conf_gate = family_confirmation.get("evidence_gate")
    if not (isinstance(conf_gate, dict) and conf_gate.get("actionable") is True):
        return None
    if not math.isfinite(close) or close <= 0.0:
        return None

    trigger_price = _ceil_tw_tick(close * (1.0 + CONFIRMATION_ORDER_TRIGGER_PCT / 100.0))
    limit_cap_price = _floor_tw_tick(close * (1.0 + CONFIRMATION_ORDER_LIMIT_CAP_PCT / 100.0))
    if trigger_price is None or limit_cap_price is None or trigger_price > limit_cap_price:
        return None

    stop_at_trigger = (
        _floor_tw_tick(trigger_price * (1.0 - definition.stop_pct / 100.0))
        if definition.stop_pct > 0
        else None
    )
    stop_at_cap = (
        _floor_tw_tick(limit_cap_price * (1.0 - definition.stop_pct / 100.0))
        if definition.stop_pct > 0
        else None
    )
    conf_metrics = family_confirmation.get("metrics") or {}
    conf_rob = family_confirmation.get("robustness") or {}
    exec_stats = family_confirmation.get("execution_stats") or {}
    return {
        "order_type": "buy_stop_limit",
        "version": CONFIRMATION_ORDER_VERSION,
        "label": "隔日轉強確認觸價買單（停損限價 +1%～+3%）",
        "trigger_price": trigger_price,
        "limit_cap_price": limit_cap_price,
        "price_range": [trigger_price, limit_cap_price],
        "trigger_pct": CONFIRMATION_ORDER_TRIGGER_PCT,
        "limit_cap_pct": CONFIRMATION_ORDER_LIMIT_CAP_PCT,
        "valid_sessions": CONFIRMATION_ORDER_VALID_SESSIONS,
        "stop_pct": definition.stop_pct,
        "stop_price_at_trigger": stop_at_trigger,
        "stop_price_at_cap": stop_at_cap,
        "time_stop_days": definition.primary_horizon,
        "exit_policy": definition.exit_policy,
        "buy_slippage_bps_assumed": CONFIRMATION_ORDER_BUY_SLIPPAGE_BPS,
        "evidence_gate": dict(conf_gate),
        "oos_comparison": {
            "sample_count": int(conf_metrics.get("sample_count") or 0),
            "fill_rate_pct": _finite(exec_stats.get("fill_rate_pct"), 2),
            "avg_return_pct": _finite(conf_metrics.get("avg_return_pct"), 3),
            "profit_factor": _finite(conf_metrics.get("profit_factor"), 3),
            "daily_t_stat": _finite(conf_metrics.get("daily_t_stat"), 3),
            "sleeve_max_drawdown_pct": _finite(conf_metrics.get("sleeve_max_drawdown_pct"), 2),
            "ev_per_signal_pct": _finite(exec_stats.get("ev_per_signal_pct"), 3),
            "missed_signals_open_avg_pct": _finite(exec_stats.get("missed_signals_open_avg_pct"), 3),
            "slip30_avg_return_pct": _finite(exec_stats.get("slip30_avg_return_pct"), 3),
            "cost_stress_pass": conf_rob.get("cost_stress_pass"),
        },
        "execution_note": (
            "需使用券商智慧條件單（觸價停損限價）：次日盤中站上觸價才啟動委託，最高追價不超過上限；"
            "未觸及觸價或開盤跳空高於上限且未回落則自動不成交。觸價單具盤中滑價風險，須併同籌碼與估值審視。"
        ),
    }


def _current_signal_rows(
    features: pd.DataFrame,
    masks: dict[str, pd.Series],
    trades: pd.DataFrame,
    family_payloads: dict[str, dict[str, Any]],
    names: dict[str, str],
    *,
    market_views: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    definitions = {
        definition.id: definition
        for definition in _decision_definitions(family_payloads).values()
    }
    trade_groups = (
        trades.groupby(["stock_id", "strategy_id"], sort=False).indices
        if not trades.empty and {"stock_id", "strategy_id"}.issubset(trades.columns)
        else {}
    )
    sorted_features, sids_arr, slice_starts, slice_ends = _stock_slices(features)
    if sorted_features.empty:
        return []
    active_mask_arrays = {
        strategy_id: (
            masks[strategy_id].reindex(sorted_features.index).fillna(False).to_numpy(dtype=bool)
            if strategy_id in masks
            else np.zeros(len(sorted_features), dtype=bool)
        )
        for strategy_id in definitions
    }
    family_gates = {
        definition.family: _family_evidence_gate(
            family_payloads.get(definition.family),
            definition.direction,
        )
        for definition in definitions.values()
    }
    family_wf_compact = {
        definition.family: _compact_metric(
            (family_payloads.get(definition.family) or {}).get("metrics") or {}
        )
        for definition in definitions.values()
    }
    current: list[dict[str, Any]] = []
    for g_start, g_end in zip(slice_starts, slice_ends):
        sid = str(sids_arr[g_start])
        g_len = g_end - g_start
        if g_len <= 0:
            continue
        original = sorted_features.iloc[g_start:g_end]
        market_view = (
            market_views[sid]
            if market_views is not None and sid in market_views
            else _market_view(original)
        )
        if market_views is not None and sid not in market_views:
            market_views[sid] = market_view
        # A stale quote or a newly detected price/session discontinuity may
        # still be shown on the raw chart, but it is not a current executable
        # research state.  Keep the per-stock directional view in
        # ``stock_decisions`` and suppress current signal/price construction.
        if market_view.get("quality_status") == "quarantined":
            continue
        row = None
        for strategy_id, definition in definitions.items():
            positions = np.flatnonzero(active_mask_arrays[strategy_id][g_start:g_end])
            if not len(positions):
                continue
            signal_position = int(positions[-1])
            age = g_len - 1 - signal_position
            if age > (3 if definition.family in {"breakout", "boll_squeeze"} else 0):
                continue
            if row is None:
                row = sorted_features.iloc[g_end - 1]
            close = float(row["close"])
            ma20 = _finite(row.get("ma20"), 4)
            atr = _finite(row.get("atr14"), 4) or close * 0.025
            gap = _finite(row.get("ma20_gap_pct"), 3)
            day_ret = _finite(row.get("day_return_pct"), 4)
            is_next_open_hold = (
                definition.family in NEXT_OPEN_HOLD_FAMILIES
                and definition.exit_policy == "time_or_emergency_stop"
            )
            is_next_open_plan = definition.family in NEXT_OPEN_RESEARCH_FAMILIES or is_next_open_hold
            if definition.direction == "avoid":
                decision = "avoid_or_reduce"
                chase = "do_not_chase"
                entry_range: list[float] = []
                stop = None
                targets: list[float] = []
                risk_reward = None
                rule_aligned = True
            elif is_next_open_plan:
                # The tested entry is tomorrow's open, which is not known now.
                # Do not substitute an untested MA20 pullback or fabricate a fill.
                decision = "wait_entry_open"
                chase = "do_not_chase"
                entry_range = []
                stop = None
                targets = []
                risk_reward = None
                rule_aligned = True
            else:
                can_buy_confirm = (
                    definition.family in {"breakout", "boll_squeeze"}
                    and age <= 3
                    and (gap is None or gap <= 8.0)
                    and (day_ret is None or day_ret <= 5.0)
                )
                if can_buy_confirm:
                    prior60_val = _finite(row.get("prior60_high"), 4)
                    breakout_floor = (
                        prior60_val
                        if definition.family == "breakout" and prior60_val is not None and prior60_val > 0
                        else close * 0.99
                    )
                    entry_low = max(breakout_floor, close * 0.99)
                    entry_high = min(close * 1.01, close + atr * 0.5)
                    if math.isfinite(entry_low) and math.isfinite(entry_high) and entry_low <= entry_high:
                        decision = "buy_on_confirmation"
                        chase = "chase_allowed"
                        rule_aligned = True
                    else:
                        # If breakout floor sits above entry_high (or entry_high overflows),
                        # fall back cleanly to a non-inverted pullback band.
                        decision = "wait_pullback"
                        chase = "pullback_only"
                        centre = ma20 or close * 0.97
                        entry_low, entry_high = centre * 0.99, centre * 1.02
                        rule_aligned = definition.family == "ma20_pullback"
                else:
                    decision = "wait_pullback"
                    chase = "pullback_only"
                    centre = ma20 or close * 0.97
                    entry_low, entry_high = centre * 0.99, centre * 1.02
                    rule_aligned = definition.family == "ma20_pullback"
                if math.isfinite(entry_low) and math.isfinite(entry_high):
                    if entry_low > entry_high:
                        entry_low, entry_high = entry_high, entry_low
                    entry_mid = entry_low * 0.5 + entry_high * 0.5
                    stop_val = entry_mid * (1.0 - definition.stop_pct / 100.0)
                    stop = stop_val if math.isfinite(stop_val) else None
                    if definition.target_pct > 0:
                        target_val = entry_mid * (1.0 + definition.target_pct / 100.0)
                        targets = [target_val] if math.isfinite(target_val) else []
                    else:
                        targets = []
                    entry_range = [entry_low, entry_high]
                    risk_reward = (
                        definition.target_pct / max(definition.stop_pct, 1e-9)
                        if definition.target_pct > 0 and targets and stop is not None
                        else None
                    )
                else:
                    entry_range = []
                    stop = None
                    targets = []
                    risk_reward = None
            technical_decision = decision
            evidence_gate = dict(family_gates[definition.family])
            if not evidence_gate["actionable"]:
                decision = "wait_backtest_evidence"
                chase = "do_not_chase"
                entry_range = []
                stop = None
                targets = []
                risk_reward = None
            finite_entry_range = [v for v in (_finite(value, 2) for value in entry_range) if v is not None]
            if len(finite_entry_range) != 2:
                finite_entry_range = []
            finite_targets = [v for v in (_finite(value, 2) for value in targets) if v is not None]
            history_positions = trade_groups.get((sid, definition.id))
            stock_history = trades.iloc[history_positions] if history_positions is not None else trades.iloc[0:0]
            ref_close_stop = (
                _finite(close * (1.0 - definition.stop_pct / 100.0), 2)
                if is_next_open_plan and definition.stop_pct > 0
                else None
            )
            confirmation_order = build_confirmation_order_plan(
                close=close,
                definition=definition,
                family_confirmation=(family_payloads.get(definition.family) or {}).get("confirmation_order"),
                parent_evidence_gate=evidence_gate,
                signal_age_bars=age,
            )
            current.append(
                {
                    "stock_id": sid,
                    "name": names.get(sid, ""),
                    "strategy_id": strategy_id,
                    "family": definition.family,
                    "signal_date": str(pd.Timestamp(sorted_features.iloc[g_start + signal_position]["date"]).date()),
                    "signal_age_bars": age,
                    "as_of": str(pd.Timestamp(row["date"]).date()),
                    "close": _finite(close, 2),
                    "regime": str(row.get("regime") or "unknown"),
                    "decision": decision,
                    "final_decision": decision,
                    "technical_decision": technical_decision,
                    "chase": chase,
                    "entry": {
                        "range": finite_entry_range,
                        "valid_bars": 3 if finite_entry_range else 0,
                        "trigger": (
                            "收盤條件成立；回測使用下一交易日開盤。尚無真實成交價，不提供月線掛單價或保證成交；先確認近期籌碼與開盤流動性。"
                            if is_next_open_plan else None
                        ),
                    },
                    "research_execution": {
                        "entry_timing": "next_trading_day_open",
                        "holding_sessions": definition.primary_horizon,
                        "stop_pct": definition.stop_pct,
                        "reference_close_stop": ref_close_stop,
                        "live_fill_verified": False,
                    } if is_next_open_plan else None,
                    "confirmation_order": confirmation_order,
                    "exit": {
                        "stop": _finite(stop, 2),
                        "targets": finite_targets,
                        "time_stop_days": definition.primary_horizon if evidence_gate["actionable"] else None,
                        "trailing_stop_pct": (
                            7.0
                            if evidence_gate["actionable"] and definition.exit_policy == "bracket_trailing"
                            else None
                        ),
                        "policy": definition.exit_policy if evidence_gate["actionable"] else None,
                        "backtest_rule_aligned": rule_aligned,
                    },
                    "risk_reward": _finite(risk_reward, 2),
                    "evidence_gate": evidence_gate,
                    "market_view": market_view,
                    "research_quality": market_view.get("quality"),
                    "is_active_signal": True,
                    "technical": {
                        "ma20": ma20,
                        "ma20_gap_pct": gap,
                        "volume_ratio": _finite(row.get("volume_ratio"), 2),
                        "day_return_pct": _finite(row.get("day_return_pct"), 2),
                        "median_turnover_20d_million": _finite(row.get("median20_traded_value_million"), 2),
                    },
                    "backtest": {
                        "stock": _compact_metric(summarize_trades(stock_history)),
                        "walk_forward_market": dict(family_wf_compact[definition.family]),
                    },
                }
            )
    current.sort(
        key=lambda item: (
            item["decision"] == "avoid_or_reduce",
            -999.0
            if (((item.get("backtest") or {}).get("walk_forward_market") or {}).get("avg_return_pct")) is None
            else float(((item.get("backtest") or {}).get("walk_forward_market") or {}).get("avg_return_pct")),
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
    themes_by_stock: dict[str, list[dict[str, Any]]] | None = None,
    *,
    market_views: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Return exactly one point-in-time decision for every covered stock.

    An inactive row is intentionally a wait decision, not a synthetic entry.
    Its stock metric describes how the stock-direction-appropriate strategy
    family did on that stock *when it actually triggered* in history.
    """
    active_by_stock: dict[str, list[dict[str, Any]]] = {}
    for item in current_signals:
        active_by_stock.setdefault(str(item.get("stock_id") or ""), []).append(item)

    decision_by_family = _decision_definitions(family_payloads)
    family_gates = {
        family: _family_evidence_gate(family_payloads.get(family), definition.direction)
        for family, definition in decision_by_family.items()
    }
    family_wf_compact = {
        family: _compact_metric((family_payloads.get(family) or {}).get("metrics") or {})
        for family in decision_by_family
    }
    trade_groups = (
        trades.groupby(["stock_id", "strategy_id"], sort=False).indices
        if not trades.empty and {"stock_id", "strategy_id"}.issubset(trades.columns)
        else {}
    )
    sorted_features, sids_arr, slice_starts, slice_ends = _stock_slices(features)
    decisions: list[dict[str, Any]] = []
    for g_start, g_end in zip(slice_starts, slice_ends):
        sid = str(sids_arr[g_start])
        if market_views is not None and sid in market_views:
            base_view = market_views[sid]
        else:
            base_view = _market_view(sorted_features.iloc[g_start:g_end])
        market_view = _with_theme_opportunity(
            base_view,
            (themes_by_stock or {}).get(sid),
        )
        quality_quarantined = market_view.get("quality_status") == "quarantined"
        candidates = [] if quality_quarantined else active_by_stock.get(sid, [])
        if candidates:
            # Distribution warnings are vetoes. Among long signals, preserve
            # an evidence-approved executable opportunity ahead of a higher
            # raw expectancy candidate whose PF/sample gate failed.
            def _cand_key(item: dict[str, Any]) -> tuple[int, float]:
                avg_ret = (((item.get("backtest") or {}).get("walk_forward_market") or {}).get("avg_return_pct"))
                return (
                    4
                    if item.get("decision") == "avoid_or_reduce"
                    else 3
                    if item.get("decision") == "buy_on_confirmation"
                    and bool((item.get("evidence_gate") or {}).get("actionable"))
                    else 2
                    if bool((item.get("evidence_gate") or {}).get("actionable"))
                    else 1,
                    -999.0 if avg_ret is None else float(avg_ret),
                )

            chosen = max(candidates, key=_cand_key)
            selected = dict(chosen)
            selected["market_view"] = market_view
            selected["research_quality"] = market_view.get("quality")
            decisions.append(selected)
            continue

        latest = sorted_features.iloc[g_end - 1]
        trend = str(latest.get("trend_regime") or "range")
        stance = str(market_view.get("stance") or "bearish")
        ret5_val = _finite(latest.get("ret5_pct"), 6)
        ret126_pct = _finite(latest.get("ret126_market_pct"), 6)
        close_val = _finite(latest.get("close"), 6)
        ma60_val = _finite(latest.get("ma60"), 6)
        ma120_val = _finite(latest.get("ma120"), 6)
        ma20_gap_val = _finite(latest.get("ma20_gap_pct"), 6)
        ah252_val = _finite(latest.get("annual_high252"), 6)
        overextended_risk = bool(
            (ret5_val is not None and ret5_val >= 5.0)
            or (ma20_gap_val is not None and ma20_gap_val >= 8.0)
        )
        if stance == "bearish" and overextended_risk:
            family = "distribution_warning"
        elif (
            ah252_val is not None
            and ah252_val > 0
            and close_val is not None
            and ma60_val is not None
            and ma120_val is not None
            and close_val > ma60_val > ma120_val
            and (close_val / ah252_val) >= 0.90
        ):
            family = "annual_high_proximity"
        elif (
            ret126_pct is not None
            and ret126_pct >= 0.80
            and close_val is not None
            and ma60_val is not None
            and close_val > ma60_val
        ):
            family = "persistent_momentum"
        elif trend == "bull" and ma20_gap_val is not None and ma20_gap_val >= 3.0:
            family = "breakout"
        else:
            family = "ma20_pullback"
        definition = decision_by_family[family]
        history_positions = trade_groups.get((sid, definition.id))
        stock_history = trades.iloc[history_positions] if history_positions is not None else trades.iloc[0:0]
        evidence_gate = dict(family_gates[family])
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
                "regime": "unknown" if quality_quarantined else str(latest.get("regime") or "unknown"),
                "decision": "wait_for_signal",
                "final_decision": "wait_for_signal",
                "chase": "do_not_chase",
                "is_active_signal": False,
                "entry": {
                    "range": [],
                    "valid_bars": 0,
                    "trigger": (
                        "策略研究資料尚未通過新鮮度／連續性檢查，不產生交易訊號。"
                        if quality_quarantined
                        else definition.description
                    ),
                },
                "confirmation_order": None,
                "exit": {
                    "stop": None,
                    "targets": [],
                    "time_stop_days": None,
                    "trailing_stop_pct": None,
                    "policy": None,
                    "backtest_rule_aligned": True,
                },
                "risk_reward": None,
                "evidence_gate": evidence_gate,
                "market_view": market_view,
                "research_quality": market_view.get("quality"),
                "technical": {
                    "ma20": None if quality_quarantined else _finite(latest.get("ma20"), 4),
                    "ma20_gap_pct": None if quality_quarantined else _finite(latest.get("ma20_gap_pct"), 3),
                    "volume_ratio": None if quality_quarantined else _finite(latest.get("volume_ratio"), 2),
                    "day_return_pct": None if quality_quarantined else _finite(latest.get("day_return_pct"), 2),
                },
                "backtest": {
                    "stock": _compact_metric(summarize_trades(stock_history)),
                    "walk_forward_market": dict(family_wf_compact[family]),
                },
            }
        )
    return decisions


def _apply_current_chip_confirmations(
    db: Session,
    as_of: date,
    decisions: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Overlay recent chip rules without pretending they have long-horizon history.

    Deduplicates collinear TDCC small-account and total-account metrics into one
    staleness-guarded ``tdcc_concentration`` factor (stale > 21d -> ``unknown``
    so stale TDCC never deadlocks active longs), pairs it with combined 5d
    capital-flow sponsorship (broker branch OR fresh Foreign+Trust net buying),
    and enforces volume-normalized fresh-session thresholds on ``exit_alert``.
    """
    branch_map = bulk_branch_nets(db, as_of, (5,))
    retail_map = bulk_custodian_structure(db, as_of)
    custodian_map = bulk_custodian_change(db, as_of)
    try:
        trust_map = bulk_trust_metrics(db, as_of, strict_recency=True)
    except TypeError:
        trust_map = bulk_trust_metrics(db, as_of)
    try:
        inst_map = bulk_institutional_5d_net(db, as_of) if db is not None else {}
    except Exception:
        inst_map = {}
    if db is None and not inst_map:
        # Allow unit tests that patch bulk_institutional_5d_net with db=None.
        try:
            maybe_mock = bulk_institutional_5d_net(db, as_of)
            if isinstance(maybe_mock, dict):
                inst_map = maybe_mock
        except Exception:
            inst_map = {}

    as_of_d = as_of.date() if isinstance(as_of, datetime) else as_of
    output: list[dict[str, Any]] = []
    for original in decisions:
        def _clean_factor(val: Any) -> float | None:
            if val is None or isinstance(val, bool) or (
                type(val).__name__ in ("bool", "bool_")
                and getattr(type(val), "__module__", "") == "numpy"
            ):
                return None
            try:
                f = float(val)
            except (TypeError, ValueError, OverflowError):
                return None
            return f if math.isfinite(f) else None

        item = dict(original)
        sid = str(item.get("stock_id") or "")
        quality_quarantined = (item.get("market_view") or {}).get("quality_status") == "quarantined"

        branch_entry = branch_map.get(sid) or {}
        branch_net = _clean_factor(branch_entry.get(5))
        branch_5d_vol_pct = _clean_factor(branch_entry.get("main_5d_vol_pct"))

        inst_entry = inst_map.get(sid) or {}
        inst_is_fresh = bool(inst_entry.get("is_fresh", True))
        inst_5d_net = _clean_factor(inst_entry.get("inst_5d_net_lots")) if inst_is_fresh else None
        inst_5d_vol_pct = _clean_factor(inst_entry.get("inst_5d_vol_pct")) if inst_is_fresh else None

        retail = retail_map.get(sid) or {}
        custodian = custodian_map.get(sid) or {}
        tdcc_date_s = (
            retail.get("tdcc_date")
            or retail.get("as_of")
            or custodian.get("tdcc_date")
            or custodian.get("as_of")
        )
        tdcc_stale = bool(retail.get("tdcc_stale")) or bool(custodian.get("tdcc_stale"))
        if not tdcc_stale and tdcc_date_s:
            parsed_tdcc = _canonical_iso_date(tdcc_date_s)
            if parsed_tdcc is not None:
                try:
                    if (as_of_d - date.fromisoformat(parsed_tdcc)).days > int(MAX_TDCC_STALE_DAYS):
                        tdcc_stale = True
                except (TypeError, ValueError, OverflowError):
                    pass

        if tdcc_stale:
            retail_change = None
            custodian_change = None
        else:
            retail_change = _clean_factor(retail.get("small_people_change")) if retail.get("available") else None
            custodian_change = _clean_factor(custodian.get("delta"))

        # 1) Deduplicated 5-day capital-flow sponsorship (broker branch OR fresh Foreign+Trust)
        if branch_net is None and inst_5d_net is None:
            capital_flow_state = "unknown"
            capital_flow_source = "broker_branch"
            capital_flow_value = None
        else:
            branch_ok = branch_net is not None and branch_net > 0.0
            inst_ok = (
                inst_5d_net is not None
                and inst_5d_net > 0.0
                and (inst_5d_vol_pct is None or inst_5d_vol_pct >= 0.5)
            )
            heavy_dump = bool(
                (branch_5d_vol_pct is not None and branch_5d_vol_pct <= -1.5)
                or (inst_5d_vol_pct is not None and inst_5d_vol_pct <= -1.5)
            )
            capital_flow_state = "pass" if ((branch_ok or inst_ok) and not heavy_dump) else "fail"
            if inst_ok and not branch_ok:
                capital_flow_source = "institutional_daily"
                capital_flow_value = _finite(inst_5d_net, 2)
            else:
                capital_flow_source = "broker_branch"
                capital_flow_value = _finite(branch_net if branch_net is not None else inst_5d_net, 2)

        # 2) Deduplicated TDCC concentration (1 combined check; stale > 21d -> unknown)
        if tdcc_stale or (retail_change is None and custodian_change is None):
            tdcc_state = "unknown"
            tdcc_value = None
        elif retail_change is not None and custodian_change is not None:
            tdcc_state = "pass" if (retail_change < 0.0 or custodian_change < 0.0) else "fail"
            tdcc_value = _finite(custodian_change, 0)
        else:
            single_tdcc = retail_change if retail_change is not None else custodian_change
            tdcc_state = "pass" if (single_tdcc is not None and single_tdcc < 0.0) else "fail"
            tdcc_value = _finite(single_tdcc, 0)

        factors = [
            {
                "id": "capital_flow_5d",
                "state": capital_flow_state,
                "value": capital_flow_value,
                "branch_5d_lots": _finite(branch_net, 2),
                "branch_5d_vol_pct": _finite(branch_5d_vol_pct, 2),
                "inst_5d_lots": _finite(inst_5d_net, 2),
                "inst_5d_vol_pct": _finite(inst_5d_vol_pct, 2),
                "source": capital_flow_source,
            },
            {
                "id": "tdcc_concentration",
                "state": tdcc_state,
                "value": tdcc_value,
                "tdcc_stale": tdcc_stale,
                "tdcc_date": str(tdcc_date_s)[:10] if tdcc_date_s else None,
                "small_people_change": _finite(retail_change, 0),
                "total_accounts_change": _finite(custodian_change, 0),
                "source": "tdcc_stale" if tdcc_stale else "tdcc",
            },
        ]
        legacy_factors = [
            {
                "id": "main_5d_buy",
                "state": "unknown" if branch_net is None else "pass" if branch_net > 0 else "fail",
                "value": _finite(branch_net, 2),
                "source": "broker_branch",
            },
            {
                "id": "retail_selling",
                "state": "unknown" if retail_change is None else "pass" if retail_change < 0 else "fail",
                "value": _finite(retail_change, 0),
                "source": "tdcc_stale" if tdcc_stale else "tdcc_small_accounts_levels_1_5",
            },
            {
                "id": "custodian_accounts_decreasing",
                "state": "unknown" if custodian_change is None else "pass" if custodian_change < 0 else "fail",
                "value": _finite(custodian_change, 0),
                "source": "tdcc_stale" if tdcc_stale else "tdcc_total_accounts",
            },
        ]

        chip_confirmed = (capital_flow_state == "pass") and (tdcc_state != "fail")
        available = sum(1 for state in factors if state["state"] != "unknown")
        passed = sum(1 for state in factors if state["state"] == "pass")
        required = 2 if tdcc_state != "unknown" else 1
        chip_status = (
            "pass"
            if chip_confirmed
            else "insufficient"
            if capital_flow_state == "unknown"
            else "fail"
        )
        item.setdefault("technical_decision", str(item.get("decision") or ""))
        item["chip_confirmation"] = {
            "status": chip_status,
            "pass_count": passed,
            "available_count": available,
            "required_count": required,
            "tdcc_stale": tdcc_stale,
            "tdcc_date": str(tdcc_date_s)[:10] if tdcc_date_s else None,
            "factors": factors,
            "legacy_factors": legacy_factors,
            "coverage_note": (
                "近 5 日資金流確認（TDCC 超過 21 日未更新，改採已驗證資金流且不以過期集保鎖死）；不屬於多年技術回測樣本"
                if tdcc_stale
                else "近期分點／法人資金流與新鮮集保（≤21日）疊加確認；不屬於多年技術回測樣本"
            ),
        }

        # 3) Hardened exit_alert: strict_recency fresh trust + volume-normalized selling
        trust_entry = trust_map.get(sid) or {}
        trust_is_fresh = bool(trust_entry.get("is_fresh", True))
        trust_net_2d = _clean_factor(trust_entry.get("net_2d_lots")) if trust_is_fresh else None
        raw_trust_vol_pct = (
            trust_entry.get("trust_2d_vol_pct")
            if trust_entry.get("trust_2d_vol_pct") is not None
            else trust_entry.get("ratio_2d_pct")
        )
        trust_2d_vol_pct = _clean_factor(raw_trust_vol_pct) if trust_is_fresh else None
        trust_as_of_s = trust_entry.get("trust_as_of") or trust_entry.get("as_of")

        use_vol_pct_rule = branch_5d_vol_pct is not None and trust_2d_vol_pct is not None
        if use_vol_pct_rule:
            main_sell_state = "pass" if branch_5d_vol_pct <= -1.5 else "fail"
            trust_sell_state = "pass" if trust_2d_vol_pct <= -1.0 else "fail"
            exit_rule = "broker_branch_5d_vol_pct_le_-1.5_and_trust_2d_vol_pct_le_-1.0"
        else:
            main_sell_state = (
                "unknown"
                if branch_net is None
                else "pass"
                if branch_net <= -50.0
                else "fail"
            )
            trust_sell_state = (
                "unknown"
                if trust_net_2d is None
                else "pass"
                if trust_net_2d <= -20.0
                else "fail"
            )
            exit_rule = "broker_branch_5d_le_-50_and_trust_2d_le_-20_fallback"

        exit_triggered = (
            not quality_quarantined
            and main_sell_state == "pass"
            and trust_sell_state == "pass"
        )
        item["exit_alert"] = {
            "triggered": exit_triggered,
            "rule": exit_rule,
            "trust_as_of": str(trust_as_of_s)[:10] if trust_as_of_s else None,
            "trust_is_fresh": trust_is_fresh,
            "factors": [
                {
                    "id": "main_5d_sell",
                    "state": main_sell_state,
                    "value": _finite(branch_5d_vol_pct if use_vol_pct_rule else branch_net, 2),
                    "lots": _finite(branch_net, 2),
                    "vol_pct": _finite(branch_5d_vol_pct, 2),
                    "source": "broker_branch",
                },
                {
                    "id": "trust_2d_sell",
                    "state": trust_sell_state,
                    "value": _finite(trust_2d_vol_pct if use_vol_pct_rule else trust_net_2d, 2),
                    "lots": _finite(trust_net_2d, 2),
                    "vol_pct": _finite(trust_2d_vol_pct, 2),
                    "source": "institutional_daily",
                },
            ],
            "trust_holding_over_15pct": "unavailable_no_authoritative_holding_series",
        }

        if item.get("decision") in {"buy_on_confirmation", "wait_pullback", "wait_entry_open"} and not chip_confirmed:
            item["decision"] = "wait_chip_confirmation"
            item["chase"] = "do_not_chase"
            item["entry"] = {
                **(item.get("entry") or {}),
                "range": [],
                "valid_bars": 0,
            }
            item["confirmation_order"] = None
            item["exit"] = {
                **(item.get("exit") or {}),
                "stop": None,
                "targets": [],
                "time_stop_days": None,
                "trailing_stop_pct": None,
                "policy": None,
            }
            item["risk_reward"] = None

        if exit_triggered:
            item["final_decision"] = "avoid_or_reduce"
            item["chase"] = "do_not_chase"
            item["entry"] = {
                **(item.get("entry") or {}),
                "range": [],
                "valid_bars": 0,
            }
            item["confirmation_order"] = None
            item["exit"] = {
                **(item.get("exit") or {}),
                "stop": None,
                "targets": [],
                "time_stop_days": None,
                "trailing_stop_pct": None,
                "policy": None,
            }
            item["risk_reward"] = None
        else:
            item["final_decision"] = str(item.get("decision") or "")
        output.append(item)
    return output


def _latest_valid_kline_date(db: Session) -> date | None:
    try:
        cols = {
            str(r[1])
            for r in db.execute(text("PRAGMA table_info(kline_technical)")).fetchall()
            if r and len(r) > 1 and r[1]
        }
    except Exception:
        cols = set()
    checks = [
        "date IS NOT NULL",
        "typeof(date) = 'text'",
        "date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*'",
    ]
    for col in ("open", "high", "low", "close", "volume"):
        if not cols or col in cols:
            checks.append(
                f"{col} IS NOT NULL AND typeof({col}) IN ('integer', 'real') AND {col} > 0 AND {col} < 9e999"
            )
    rows = db.execute(
        text(
            f"""
            SELECT DISTINCT date FROM kline_technical
            WHERE {' AND '.join(checks)}
            ORDER BY date DESC
            """
        )
    ).fetchall()
    for row in rows:
        if not row or row[0] is None or isinstance(row[0], (bytes, bytearray)):
            continue
        raw = str(row[0]).strip()[:10]
        if len(raw) != 10 or raw[4] != "-" or raw[7] != "-":
            continue
        try:
            return date.fromisoformat(raw)
        except (TypeError, ValueError, OverflowError):
            continue
    return None


def build_strategy_lab_payload(db: Session, as_of: date | None = None) -> dict[str, Any]:
    if as_of is None:
        as_of = _latest_valid_kline_date(db)
        if as_of is None:
            return {"status": "unavailable", "reason": "no_kline_data", "model_version": MODEL_VERSION}
    start = as_of - timedelta(days=365 * 10 + 180)
    query = text(
        """
        SELECT k.stock_id, k.date, k.open, k.high, k.low, k.close, k.volume
        FROM kline_technical k
        JOIN stock_basic s ON s.stock_id=k.stock_id
        WHERE k.date BETWEEN :start AND :end
          AND typeof(k.date) = 'text'
          AND k.date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*'
          AND LENGTH(k.stock_id)=4
          AND k.stock_id GLOB '[0-9][0-9][0-9][0-9]'
          AND k.open IS NOT NULL AND typeof(k.open) IN ('integer', 'real') AND k.open>0 AND k.open<9e999
          AND k.high IS NOT NULL AND typeof(k.high) IN ('integer', 'real') AND k.high>0 AND k.high<9e999
          AND k.low IS NOT NULL AND typeof(k.low) IN ('integer', 'real') AND k.low>0 AND k.low<9e999
          AND k.close IS NOT NULL AND typeof(k.close) IN ('integer', 'real') AND k.close>0 AND k.close<9e999
          AND k.volume IS NOT NULL AND typeof(k.volume) IN ('integer', 'real') AND k.volume>0 AND k.volume<9e999
        ORDER BY k.stock_id, k.date
        """
    )
    raw = pd.read_sql_query(
        query,
        db.connection(),
        params={"start": start.isoformat(), "end": f"{as_of.isoformat()}~"},
    )
    if raw.empty:
        return {"status": "unavailable", "reason": "no_eligible_kline_data", "model_version": MODEL_VERSION}
    names = {
        str(row[0]): str(row[1] or "")
        for row in db.execute(text("SELECT stock_id, name FROM stock_basic")).fetchall()
    }
    features, market = build_kline_features(raw, as_of=as_of)
    if features.empty:
        return {"status": "unavailable", "reason": "no_eligible_kline_data", "model_version": MODEL_VERSION}
    masks = strategy_masks(features)
    trades, skipped = evaluate_strategy_records(features, masks=masks)
    evaluation_start = as_of - timedelta(days=365 * 10)
    if not trades.empty:
        trades = trades[trades["signal_date"] >= evaluation_start.isoformat()].reset_index(drop=True)
    if trades.empty:
        return {
            "status": "unavailable",
            "reason": "no_strategy_trades",
            "model_version": MODEL_VERSION,
            "as_of": as_of.isoformat(),
        }
    trades = _attach_summary_codes(trades)
    empty_trades = trades.iloc[0:0]
    trades_by_strategy = {
        str(sid): group for sid, group in trades.groupby("strategy_id", sort=False)
    }
    trades_by_family = {
        str(fam): group for fam, group in trades.groupby("family", sort=False)
    }
    variants = [
        _variant_payload(
            trades,
            definition,
            as_of,
            subset_override=trades_by_strategy.get(definition.id, empty_trades),
        )
        for definition in STRATEGIES
    ]
    families = {definition.family for definition in STRATEGIES}
    family_payloads = {
        family: walk_forward_family(
            trades,
            family,
            family_trades_override=trades_by_family.get(family, empty_trades),
        )
        for family in sorted(families)
    }
    confirmation_orders_by_family = evaluate_confirmation_order_families(
        features,
        masks,
        family_payloads,
        evaluation_start.isoformat(),
    )
    for family, conf_payload in confirmation_orders_by_family.items():
        if family in family_payloads:
            family_payloads[family]["confirmation_order"] = conf_payload
    family_evidence_gates = {
        family: _family_evidence_gate(payload, str(payload.get("direction") or "long"))
        for family, payload in family_payloads.items()
    }
    shared_market_views: dict[str, dict[str, Any]] = {}
    current = _current_signal_rows(
        features,
        masks,
        trades,
        family_payloads,
        names,
        market_views=shared_market_views,
    )
    from backend.services.industry_taxonomy import load_stock_segments

    curated_themes = {
        str(stock_id): list((payload or {}).get("themes") or [])
        for stock_id, payload in (load_stock_segments().get("stocks") or {}).items()
    }
    db_themes: dict[str, list[dict[str, Any]]] = {}
    try:
        bind = db.get_bind()
        if bind is not None and sa_inspect(bind).has_table("company_profile_cache"):
            profile_rows = db.execute(
                text("SELECT stock_id, themes_json FROM company_profile_cache")
            ).fetchall()
            for row in profile_rows:
                if not row or not row[0]:
                    continue
                try:
                    parsed = json.loads(str(row[1] or "[]"))
                except Exception:
                    parsed = []
                if isinstance(parsed, list):
                    db_themes[str(row[0])] = [
                        item for item in parsed if isinstance(item, dict)
                    ]
    except Exception:
        db_themes = {}
    themes_by_stock = {
        stock_id: list(themes or curated_themes.get(stock_id) or [])
        for stock_id, themes in db_themes.items()
    }
    for stock_id, themes in curated_themes.items():
        themes_by_stock.setdefault(stock_id, themes)
    for item in current:
        sid = str(item.get("stock_id") or "")
        item["market_view"] = _with_theme_opportunity(
            item.get("market_view") or {},
            themes_by_stock.get(sid),
        )
    stock_decisions = _stock_decision_rows(
        features,
        current,
        trades,
        family_payloads,
        names,
        themes_by_stock,
        market_views=shared_market_views,
    )
    current_count = len(current)
    overlaid = _apply_current_chip_confirmations(db, as_of, [*current, *stock_decisions])
    current = overlaid[:current_count]
    stock_decisions = overlaid[current_count:]
    recent_market = market.tail(1).to_dict("records")
    as_of_iso = as_of.isoformat()
    branch_coverage = db.execute(
        text(
            """
            SELECT MIN(date), MAX(date), COUNT(DISTINCT date), COUNT(DISTINCT stock_id)
            FROM daily_chip
            WHERE date<=:as_of
            """
        ),
        {"as_of": as_of_iso},
    ).fetchone()
    institutional_coverage = db.execute(
        text(
            """
            SELECT MIN(date), MAX(date), COUNT(DISTINCT date), COUNT(DISTINCT stock_id)
            FROM institutional_daily
            WHERE date<=:as_of
            """
        ),
        {"as_of": as_of_iso},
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
        {"start": (as_of - timedelta(days=90)).isoformat(), "as_of": as_of_iso},
    ).fetchall()
    branch_stock_days = [int(row[1] or 0) for row in branch_stock_rows]
    sorted_features, _, f_starts, f_ends = _stock_slices(features)
    bars_per_stock = np.array(f_ends, dtype=np.int64) - np.array(f_starts, dtype=np.int64)
    latest_indices = [end - 1 for end in f_ends]
    latest_research_rows = sorted_features.iloc[latest_indices]
    stale_current = latest_research_rows["research_current_stale"].fillna(False).astype(bool)
    post_discontinuity_current = (
        (latest_research_rows["research_segment_id"] > 0)
        & (
            latest_research_rows["research_segment_position"] + 1
            < RESEARCH_MIN_POST_DISCONTINUITY_BARS
        )
    )
    quarantined_current = stale_current | post_discontinuity_current
    payload = {
        "status": "ready",
        "model_version": MODEL_VERSION,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "as_of": str(as_of),
        "decision_use": "作為入場／出場研究輔助，不是獲利保證",
        "evidence_policy": {
            "rule": "actionable_only_when_walk_forward_net_expectancy_positive_and_profit_factor_above_one",
            "actionable_family_count": sum(1 for item in family_evidence_gates.values() if item["actionable"]),
            "actionable_long_family_count": sum(
                1
                for family, item in family_evidence_gates.items()
                if item["actionable"]
                and str((family_payloads.get(family) or {}).get("direction") or "long") == "long"
            ),
            "actionable_avoid_family_count": sum(
                1
                for family, item in family_evidence_gates.items()
                if item["actionable"]
                and str((family_payloads.get(family) or {}).get("direction") or "long") == "avoid"
            ),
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
            "exit_policies": {
                "bracket_trailing": "predeclared stop and target; after +8% MFE, a next-bar trailing stop raises risk to max(+1% entry floor, 7% below peak)",
                "time_or_emergency_stop": "close on the predeclared time horizon unless an emergency stop occurs first; no fixed target or trailing stop",
                "avoidance_horizon": "measure the avoided forward decline at a fixed horizon; no short entry, stop, target, or trailing stop",
            },
            "selection": "source_rule_and_predeclared_variant; expanding-window selection then next-year test",
            "research_extensions": {
                "families": sorted(NEXT_OPEN_RESEARCH_FAMILIES),
                "variants_per_family": 2,
                "evidence_class": "retrospective_walk_forward_not_prospective_live_validation",
                "reference_scope": "independent_Taiwan_OHLCV_hypotheses_not_replications_of_paper_returns",
                "cost_stress": "selected_OOS_trades_only; additional_0.20_percentage_point_return_haircut; no_reselection",
            },
            "win_rate_interval": "Wilson 95%",
            "max_drawdown": "equal-weight exit-date cohort curve; overlapping signals are not a deployable portfolio",
            "sleeve_max_drawdown": "equal-trade-notional 1/(H*k_bar) daily exit-cohort sleeve curve alongside equal-weight cohort drawdown",
            "price_basis": "stored OHLC; returns are price returns and may not include cash dividends",
            "missing_data": "missing factors are unavailable, never zero-filled",
            "research_data_quality": {
                "boundary_rule": "calendar_gap_gt_14_or_abs_raw_return_pct_gt_35",
                "minimum_post_boundary_bars": RESEARCH_MIN_POST_DISCONTINUITY_BARS,
                "latest_bar_max_lag_days": RESEARCH_MAX_LATEST_BAR_LAG_DAYS,
                "quarantine_effect": "no_cross_boundary_returns_labels_breadth_or_current_execution_prices",
                "raw_chart_ohlcv": "preserved_unchanged_for_audit",
            },
            "current_chip_confirmation": {
                "rule": "capital_flow_5d_and_fresh_tdcc_concentration_non_dispersing",
                "factors": ["capital_flow_5d", "tdcc_concentration"],
                "max_tdcc_stale_days": int(MAX_TDCC_STALE_DAYS),
                "history_boundary": "recent overlay only; excluded from long-horizon technical metrics",
            },
            "confirmation_order": {
                "version": CONFIRMATION_ORDER_VERSION,
                "order_type": "buy_stop_limit",
                "families": sorted(CONFIRMATION_ORDER_FAMILIES),
                "trigger_pct": CONFIRMATION_ORDER_TRIGGER_PCT,
                "limit_cap_pct": CONFIRMATION_ORDER_LIMIT_CAP_PCT,
                "valid_sessions": CONFIRMATION_ORDER_VALID_SESSIONS,
                "tick_rounding": "twse_tpex_official_ceil_trigger_floor_cap",
                "buy_slippage_bps": CONFIRMATION_ORDER_BUY_SLIPPAGE_BPS,
                "stress_buy_slippage_bps": CONFIRMATION_ORDER_STRESS_BUY_SLIPPAGE_BPS,
                "intraday_fill_bar_policy": "conservative_stop_first_no_day0_target_or_trailing_peak",
                "passive_dip_limit_policy": "not_offered_due_to_empirical_adverse_selection",
            },
            "market_view": {
                "calibration_id": MARKET_VIEW_CALIBRATION_ID,
                "source_report": "docs/reports/strategy_regression_analysis.md",
                "ohlcv_weights": dict(MARKET_VIEW_CALIBRATED_OHLCV_WEIGHTS),
                "total_weights": dict(_MARKET_VIEW_WEIGHTS),
                "theme_overlay_max_weight": _MARKET_VIEW_WEIGHTS["theme_opportunity"],
                "volatility_basis": "downside_semi_volatility_20d",
                "annual_high_proximity_center": ANNUAL_HIGH_PROXIMITY_CENTER,
                "zero_weighted_legacy_factors": [
                    "trend",
                    "industry_relative_strength",
                    "signed_volume",
                ],
            },
        },
        "coverage": {
            "kline_rows": int(len(raw)),
            "feature_rows": int(len(features)),
            "stocks": int(features["stock_id"].nunique()),
            "first_date": str(features["date"].min().date()),
            "last_date": str(features["date"].max().date()),
            "evaluation_first_date": evaluation_start.isoformat(),
            "evaluation_years": 10,
            "stocks_with_1200_bars": int((bars_per_stock >= 1200).sum()),
            "stocks_with_1280_bars": int((bars_per_stock >= 1280).sum()),
            "stocks_with_2400_bars": int((bars_per_stock >= 2400).sum()),
            "underfilled_or_recent_listings": int((bars_per_stock < 1280).sum()),
            "research_quality": {
                "discontinuity_rows": int(features["research_discontinuity"].fillna(False).astype(bool).sum()),
                "stale_current_stocks": int(stale_current.sum()),
                "post_discontinuity_current_stocks": int(post_discontinuity_current.sum()),
                "current_quarantined_stocks": int(quarantined_current.sum()),
                "policy": {
                    "max_consecutive_gap_days": RESEARCH_MAX_CONSECUTIVE_GAP_DAYS,
                    "max_abs_raw_return_pct": RESEARCH_MAX_ABS_RAW_RETURN_PCT,
                    "max_latest_bar_lag_days": RESEARCH_MAX_LATEST_BAR_LAG_DAYS,
                    "minimum_post_discontinuity_bars": RESEARCH_MIN_POST_DISCONTINUITY_BARS,
                },
                "raw_chart_rows_preserved": True,
                "effect": "excluded_from_returns_signals_backtest_labels_and_market_breadth",
            },
            "branch": {
                "first_date": str(branch_coverage[0])[:10] if branch_coverage and branch_coverage[0] else None,
                "last_date": str(branch_coverage[1])[:10] if branch_coverage and branch_coverage[1] else None,
                "trading_days": int(branch_coverage[2] or 0) if branch_coverage else 0,
                "stocks": int(branch_coverage[3] or 0) if branch_coverage else 0,
                "target_trading_days": 60,
                "stocks_with_45_days": sum(1 for value in branch_stock_days if value >= 45),
                "stocks_with_60_days": sum(1 for value in branch_stock_days if value >= 60),
                "stocks_with_target_days": sum(1 for value in branch_stock_days if value >= 60),
                "median_stock_days": _finite(np.median(branch_stock_days) if branch_stock_days else None, 1),
            },
            "institutional": {
                "first_date": str(institutional_coverage[0])[:10] if institutional_coverage and institutional_coverage[0] else None,
                "last_date": str(institutional_coverage[1])[:10] if institutional_coverage and institutional_coverage[1] else None,
                "trading_days": int(institutional_coverage[2] or 0) if institutional_coverage else 0,
                "stocks": int(institutional_coverage[3] or 0) if institutional_coverage else 0,
            },
            "branch_note": "Results use each stock's available technical history, up to ten years. Broker-branch history is a separate 60-session overlay and must not be presented as long-horizon evidence.",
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
            "上升趨勢短線超跌與年度高點策略是台股 OHLCV 研究假說；海外論文績效不能直接移植，逐年時間切分也不等於新增策略之後的前瞻實盤驗證。",
            "成本壓力測試在既有完整成本後每筆再扣 0.20 個百分點，不重選版本；不是已觀測的真實成交成本。",
            "公開文章的成功案例不是可稽核的總勝率；本頁數字全由專案資料獨立計算。",
            "回測最多使用十年且只包含能以 K 線還原的技術基線；尚未完成十年回補的股票按實際可得期間計算，分點／TDCC／法人完整策略只能在各自實際歷史覆蓋內驗證。",
            "受除權息、漲跌停、停牌與未還原價格影響的交易需再以逐筆或還原資料複核。",
            "策略研究層會在長交易空窗或極端原始價差處分段並隔離當前決策；原始圖表 OHLCV 不會因此被改寫。",
            "調參後表現可能過度擬合；因此同時顯示原始規則、優化版、逐年與 walk-forward 樣本外結果。",
            "隔日轉強確認觸價買單（停損限價 +1%～+3%）僅提供予經樣本外驗證之特定家族，須透過券商智慧條件單執行且具盤中觸價滑價風險；低接限價單因 10 年實證逆向選擇顯著落後隔日開盤而不予提供。",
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
        existing_cols = {
            str(r[1])
            for r in db.execute(text(f"PRAGMA table_info({table_name})")).fetchall()
            if r and len(r) > 1 and r[1]
        }
        active_cols = tuple(c for c in columns if not existing_cols or c in existing_cols)
        if not active_cols:
            continue
        sum_sql = ", ".join(
            f"ROUND(COALESCE(SUM(CASE WHEN typeof({column}) IN ('integer', 'real') AND ABS({column}) < 9e999 THEN CAST({column} AS REAL) ELSE 0.0 END),0),6) AS {column}_sum"
            for column in active_cols
        )
        weighted_sql = ", ".join(
            f"ROUND(COALESCE(SUM(((rowid % 1000003)+1)*CASE WHEN typeof({column}) IN ('integer', 'real') AND ABS({column}) < 9e999 THEN CAST({column} AS REAL) ELSE 0.0 END),0),6) AS {column}_weighted"
            for column in active_cols
        )
        row = db.execute(
            text(
                f"SELECT COUNT(*) AS rows_n, MAX(CASE WHEN typeof(date) = 'text' THEN date ELSE NULL END) AS last_date, MAX(rowid) AS last_rowid, "
                f"{sum_sql}, {weighted_sql} FROM {table_name}"
            )
        ).fetchone()
        output[table_name] = {
            "rows": int(row[0] or 0) if row else 0,
            "last_date": str(row[1])[:10] if row and row[1] is not None else None,
            "last_rowid": int(row[2] or 0) if row else 0,
            "value_sums": {
                column: _finite(row[3 + idx], 6) if row else 0.0
                for idx, column in enumerate(active_cols)
            },
            "weighted_sums": {
                column: _finite(row[3 + len(active_cols) + idx], 6) if row else 0.0
                for idx, column in enumerate(active_cols)
            },
        }
    if inspector.has_table("company_profile_cache"):
        profile_rows = db.execute(
            text(
                """
                SELECT stock_id, profile_json, themes_json, source_status
                FROM company_profile_cache
                ORDER BY stock_id
                """
            )
        ).fetchall()
        digest = hashlib.sha256()
        for row in profile_rows:
            digest.update(
                json.dumps(
                    [None if value is None else str(value) for value in row],
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode("utf-8")
            )
            digest.update(b"\n")
        output["company_profile_cache"] = {
            "rows": len(profile_rows),
            "content_sha256": digest.hexdigest(),
        }
    output["market_view_calibration"] = {
        "id": MARKET_VIEW_CALIBRATION_ID,
        "weights": dict(_MARKET_VIEW_WEIGHTS),
    }
    output["confirmation_order"] = {
        "version": CONFIRMATION_ORDER_VERSION,
        "families": sorted(CONFIRMATION_ORDER_FAMILIES),
    }
    return _json_ready(output)


def get_strategy_lab_snapshot(db: Session, force: bool = False) -> dict[str, Any]:
    ensure_strategy_lab_table(db)
    latest_d = _latest_valid_kline_date(db)
    if latest_d is None:
        return {"status": "unavailable", "reason": "no_kline_data", "model_version": MODEL_VERSION}
    as_of = latest_d.isoformat()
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
    payload = _json_ready(
        {
            **build_strategy_lab_payload(db, latest_d),
            "source_watermark": source_watermark,
        }
    )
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
    """Read the latest persisted snapshot without triggering a long-history rebuild."""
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
