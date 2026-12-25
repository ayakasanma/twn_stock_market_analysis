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
    bulk_branch_nets,
    bulk_custodian_change,
    bulk_custodian_structure,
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

_MARKET_VIEW_WEIGHTS = {
    "trend": 0.35,
    "industry_relative_strength": 0.20,
    "signed_volume": 0.15,
    "chip": 0.10,
    "valuation": 0.10,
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

    history = stock_history.sort_values("date")
    if history.empty:
        return {
            "status": "quarantined",
            "reason_codes": ["no_valid_research_bars"],
            "latest_bar_date": None,
            "latest_bar_lag_days": None,
            "effect": "excluded_from_returns_signals_backtest_labels_and_market_breadth",
        }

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

    discontinuities = (
        history[history["research_discontinuity"].fillna(False).astype(bool)]
        if "research_discontinuity" in history.columns
        else history.iloc[0:0]
    )
    last_discontinuity: dict[str, Any] | None = None
    if not discontinuities.empty:
        boundary = discontinuities.iloc[-1]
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


def _market_view(stock_history: pd.DataFrame) -> dict[str, Any]:
    """Return a deterministic OHLCV inclination, independent of trade permission.

    The score uses only factors available at the latest bar and renormalizes by
    their available weights. Missing industry, chip, and valuation factors do
    not become zero scores. This is a directional view, not a probability and
    never bypasses the walk-forward evidence gate.
    """
    history = stock_history.sort_values("date")
    if history.empty:
        return {
            "stance": "bearish",
            "score": 0.0,
            "confidence": "low",
            "coverage_ratio": 0.0,
            "drivers": [],
            "tie_breaker": {"used": "non_positive_default", "value": None},
            "missing_factors": list(_MARKET_VIEW_WEIGHTS),
            "note": "directional_inclination_not_probability_or_execution_permission",
        }

    quality = _research_quality(history)
    quality_quarantined = quality["status"] != "usable"
    if "research_segment_id" in history.columns:
        latest_segment = history.iloc[-1].get("research_segment_id")
        history = history[history["research_segment_id"] == latest_segment]

    latest = history.iloc[-1]
    drivers: list[dict[str, Any]] = []

    trend_components: list[tuple[str, float, float]] = []
    close = _finite(latest.get("close"), 8)
    ma20 = _finite(latest.get("ma20"), 8)
    ma60 = _finite(latest.get("ma60"), 8)
    if not quality_quarantined and close is not None and ma20 is not None and ma20 > 0:
        value = (close / ma20 - 1.0) * 100.0
        score = _scaled_market_view_component(value, 8.0)
        if score is not None:
            trend_components.append(("close_vs_ma20_pct", value, score))
    if not quality_quarantined and ma20 is not None and ma60 is not None and ma60 > 0:
        value = (ma20 / ma60 - 1.0) * 100.0
        score = _scaled_market_view_component(value, 8.0)
        if score is not None:
            trend_components.append(("ma20_vs_ma60_pct", value, score))
    for component_id, column, full_scale in (
        ("ma20_slope_pct", "ma20_slope_pct", 0.5),
        ("return_20d_pct", "ret20_pct", 15.0),
    ):
        value = None if quality_quarantined else _finite(latest.get(column), 8)
        score = _scaled_market_view_component(value, full_scale)
        if value is not None and score is not None:
            trend_components.append((component_id, value, score))
    if trend_components:
        trend_score = sum(item[2] for item in trend_components) / len(trend_components)
        drivers.append(
            {
                "id": "trend",
                "weight": _MARKET_VIEW_WEIGHTS["trend"],
                "score": _finite(trend_score, 2),
                "components": [
                    {"id": component_id, "value": _finite(value, 4), "score": _finite(score, 2)}
                    for component_id, value, score in trend_components
                ],
            }
        )

    if not quality_quarantined and {"close", "volume"}.issubset(history.columns):
        recent = history.tail(21).copy()
        recent_close = pd.to_numeric(recent["close"], errors="coerce")
        recent_volume = pd.to_numeric(recent["volume"], errors="coerce")
        close_change = recent_close.diff()
        valid_signed = close_change.notna() & recent_volume.notna() & (recent_volume > 0)
        if int(valid_signed.sum()) >= 5:
            valid_volume = recent_volume[valid_signed]
            signed_ratio = float((np.sign(close_change[valid_signed]) * valid_volume).sum() / valid_volume.sum())
            drivers.append(
                {
                    "id": "signed_volume",
                    "weight": _MARKET_VIEW_WEIGHTS["signed_volume"],
                    "score": _finite(signed_ratio * 100.0, 2),
                    "observations": int(valid_signed.sum()),
                    "signed_volume_ratio": _finite(signed_ratio, 4),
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
    if quality_quarantined:
        confidence = "low"
    elif coverage_ratio >= 0.50 and absolute_score >= 45.0:
        confidence = "high"
    elif coverage_ratio >= 0.40 and absolute_score >= 20.0:
        confidence = "medium"
    else:
        confidence = "low"
    available_ids = {str(driver["id"]) for driver in drivers}
    return {
        "stance": stance,
        "score": _finite(weighted_score, 2) or 0.0,
        "confidence": confidence,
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
    confidence = (
        "low"
        if quality_quarantined
        else "high"
        if coverage_ratio >= 0.60 and absolute_score >= 45.0
        else "medium"
        if coverage_ratio >= 0.50 and absolute_score >= 20.0
        else "low"
    )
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


def _series_rolling(series: pd.Series, keys: list[pd.Series], window: int, min_periods: int, op: str) -> pd.Series:
    rolled = getattr(series.groupby(keys, sort=False).rolling(window, min_periods=min_periods), op)()
    return rolled.droplevel(list(range(rolled.index.nlevels - 1)))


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
    df["date"] = pd.to_datetime(df["date"])
    for column in ["open", "high", "low", "close", "volume"]:
        df[column] = pd.to_numeric(df[column], errors="coerce")
    df = df.dropna(subset=["date", "open", "high", "low", "close", "volume"]).sort_values(["stock_id", "date"])
    ohlcv = df[["open", "high", "low", "close", "volume"]].to_numpy(dtype=float)
    valid_mask = np.isfinite(ohlcv).all(axis=1) & (ohlcv > 0).all(axis=1)
    df = df.loc[valid_mask].copy().reset_index(drop=True)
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

    raw_grouped = df.groupby("stock_id", sort=False, group_keys=False)
    previous_date = raw_grouped["date"].shift(1)
    raw_previous_close = raw_grouped["close"].shift(1)
    df["research_gap_calendar_days"] = (df["date"] - previous_date).dt.days.astype("float32")
    df["research_raw_return_pct"] = (
        (df["close"] / raw_previous_close - 1.0) * 100.0
    ).astype("float32")
    df["research_discontinuity"] = previous_date.notna() & (
        (df["research_gap_calendar_days"] > RESEARCH_MAX_CONSECUTIVE_GAP_DAYS)
        | (df["research_raw_return_pct"].abs() > RESEARCH_MAX_ABS_RAW_RETURN_PCT)
    )
    df["research_segment_id"] = (
        df["research_discontinuity"].astype("int16").groupby(df["stock_id"], sort=False).cumsum().astype("int16")
    )
    df["research_segment_position"] = (
        df.groupby(["stock_id", "research_segment_id"], sort=False).cumcount().astype("int32")
    )

    reference_date = pd.Timestamp(as_of) if as_of is not None else pd.Timestamp(df["date"].max())
    if reference_date.tzinfo is not None:
        reference_date = reference_date.tz_localize(None)
    reference_date = reference_date.normalize()
    latest_dates = raw_grouped["date"].transform("max")
    df["research_latest_bar_lag_days"] = (
        (reference_date - latest_dates).dt.days.clip(lower=0).fillna(0).astype("int32")
    )
    df["research_current_stale"] = (
        df["research_latest_bar_lag_days"] > RESEARCH_MAX_LATEST_BAR_LAG_DAYS
    )

    grouped = df.groupby(["stock_id", "research_segment_id"], sort=False, group_keys=False)

    df["prev_close"] = grouped["close"].shift(1)
    df["day_return_pct"] = (df["close"] / df["prev_close"] - 1.0) * 100.0
    df["ma5"] = _rolling(grouped, "close", 5)
    df["ma20"] = _rolling(grouped, "close", 20)
    df["ma60"] = _rolling(grouped, "close", 60)
    df["ma120"] = _rolling(grouped, "close", 120)
    # Keep float64 precision so ma120 > ma120_20d_ago and close / annual_high252 <= 1.0 are exact.
    df["ma120_20d_ago"] = grouped["ma120"].shift(20)
    # The current bar is known at the signal close; require a full uninterrupted
    # 252-observation anchor, never a short-history/new-listing approximation.
    df["annual_high252"] = _rolling(grouped, "high", 252, op="max")
    previous_ma20 = grouped["ma20"].shift(1)
    df["ma20_slope_pct"] = (df["ma20"] / previous_ma20 - 1.0) * 100.0
    df["ma20_gap_pct"] = (df["close"] / df["ma20"] - 1.0) * 100.0
    df["ret5_pct"] = (df["close"] / grouped["close"].shift(5) - 1.0) * 100.0
    df["ret20_pct"] = (df["close"] / grouped["close"].shift(20) - 1.0) * 100.0
    df["ret60_pct"] = (df["close"] / grouped["close"].shift(60) - 1.0) * 100.0
    df["ret126_pct"] = (df["close"] / grouped["close"].shift(126) - 1.0) * 100.0
    monthly_returns = []
    for month in range(1, 7):
        recent_offset = 21 * (month - 1)
        older_offset = 21 * month
        recent_close = grouped["close"].shift(recent_offset) if recent_offset else df["close"]
        older_close = grouped["close"].shift(older_offset)
        monthly_returns.append((recent_close / older_close - 1.0).rename(f"month_return_{month}"))
    monthly_frame = pd.concat(monthly_returns, axis=1)
    df["positive_months_6"] = (monthly_frame > 0).sum(axis=1).where(monthly_frame.notna().all(axis=1))
    df["ret126_market_pct"] = df.groupby("date")["ret126_pct"].rank(pct=True, method="average")
    research_groups = [df["stock_id"], df["research_segment_id"]]
    df["prior20_high"] = _series_rolling(grouped["high"].shift(1), research_groups, 20, 20, "max")
    df["prior60_high"] = _series_rolling(grouped["high"].shift(1), research_groups, 60, 60, "max")
    df["prior20_low"] = _series_rolling(grouped["low"].shift(1), research_groups, 20, 20, "min")
    df["avg20_volume"] = _series_rolling(grouped["volume"].shift(1), research_groups, 20, 15, "mean")
    df["volume_ratio"] = df["volume"] / df["avg20_volume"].replace(0, np.nan)
    traded_value_million = df["close"] * df["volume"] / 1000.0
    shifted_traded_value = traded_value_million.groupby(research_groups, sort=False).shift(1)
    df["median20_traded_value_million"] = _series_rolling(shifted_traded_value, research_groups, 20, 15, "median")
    signed_volume = np.sign(df["day_return_pct"]) * df["volume"]
    signed_sum20 = _series_rolling(signed_volume, research_groups, 20, 15, "sum")
    volume_sum20 = _series_rolling(df["volume"], research_groups, 20, 15, "sum")
    df["signed_volume20"] = signed_sum20 / volume_sum20.replace(0, np.nan)
    std20 = _rolling(grouped, "close", 20, op="std")
    df["boll_upper"] = df["ma20"] + std20 * 2.0
    df["boll_lower"] = df["ma20"] - std20 * 2.0
    df["boll_width_pct"] = (df["boll_upper"] - df["boll_lower"]) / df["ma20"] * 100.0
    df["prev_boll_width_pct"] = grouped["boll_width_pct"].shift(1)
    previous_close = df["prev_close"]
    true_range = pd.concat(
        [
            (df["high"] - df["low"]).abs(),
            (df["high"] - previous_close).abs(),
            (df["low"] - previous_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    df["atr14"] = _series_rolling(true_range, research_groups, 14, 10, "mean")
    df["volatility20"] = _series_rolling(df["day_return_pct"], research_groups, 20, 15, "std")
    shifted_ma_gap = grouped["ma20_gap_pct"].shift(1)
    rolled_q10 = shifted_ma_gap.groupby(research_groups, sort=False).rolling(252, min_periods=120).quantile(0.10)
    df["ma_gap_q10"] = rolled_q10.droplevel(list(range(rolled_q10.index.nlevels - 1)))

    market = (
        df[~df["research_discontinuity"]]
        .dropna(subset=["ma20", "ret20_pct"])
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
    research_eligible = (
        ~features["research_discontinuity"].fillna(False).astype(bool)
        if "research_discontinuity" in features.columns
        else pd.Series(True, index=features.index)
    )
    liquid = (features["volume"].fillna(0) >= 500) & research_eligible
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
    persistent_momentum = (
        liquid
        & (features["positive_months_6"] >= 5)
        & (features["ret126_market_pct"] >= 0.80)
        & (features["close"] > features["ma60"])
        & (features["median20_traded_value_million"] >= 20.0)
    )
    signed_volume_continuation = (
        liquid
        & (features["signed_volume20"] >= 0.25)
        & (features["ret20_pct"] >= 8.0)
        & (features["close"] > features["ma20"])
        & (features["ma20"] > features["ma60"])
    )
    research_liquid = liquid & (features["median20_traded_value_million"] >= 20.0)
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
        "breakout_no_chase": breakout
        & features["day_return_pct"].between(0.0, 5.0)
        & (features["ma20_gap_pct"] <= 10.0)
        & (features["trend_regime"] != "bear"),
        "breakout_hold20": breakout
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
        "floor_reversal_hold20": floor,
        "distribution_warning_base": distribution,
        "distribution_warning_confirmed": distribution
        & ((features["close"] < features["ma5"]) | (features["trend_regime"] != "bull")),
        "persistent_momentum_base": persistent_momentum,
        "persistent_momentum_regime": persistent_momentum
        & (features["trend_regime"] != "bear")
        & (features["ret126_market_pct"] >= 0.85)
        & features["day_return_pct"].between(-4.0, 5.0),
        "persistent_momentum_hold20": persistent_momentum,
        "signed_volume_base": signed_volume_continuation,
        "signed_volume_confirmed": signed_volume_continuation
        & (features["signed_volume20"] >= 0.30)
        & (features["trend_regime"] != "bear")
        & features["day_return_pct"].between(-3.0, 5.0)
        & features["volume_ratio"].between(0.60, 3.0),
        "signed_volume_hold20": signed_volume_continuation,
        "trend_filtered_reversion_base": trend_reversion,
        "trend_filtered_reversion_deep": trend_reversion & (features["ret5_pct"] <= -5.0),
        "annual_high_proximity_base": annual_high,
        "annual_high_proximity_tight": annual_high & (annual_proximity >= 0.98),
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
    """Conservative, predeclared exit simulation for one long trade."""
    stop = entry_open * (1.0 - definition.stop_pct / 100.0)
    uses_bracket = definition.exit_policy == "bracket_trailing"
    target = (
        entry_open * (1.0 + definition.target_pct / 100.0)
        if uses_bracket and definition.target_pct > 0
        else None
    )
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
        if target is not None and low <= stop and high >= target:
            exit_price, reason = stop, "stop_first_same_bar"
            exit_date = str(pd.Timestamp(bar["date"]).date())
            break
        if low <= stop:
            exit_price, reason = stop, "risk_stop"
            exit_date = str(pd.Timestamp(bar["date"]).date())
            break
        if target is not None and high >= target:
            exit_price, reason = target, "target"
            exit_date = str(pd.Timestamp(bar["date"]).date())
            break
        peak = max(peak, high)
        if uses_bracket and peak >= entry_open * 1.05:
            trailing = peak * 0.93
            stop = max(stop, trailing)
            if low <= stop:
                exit_price, reason = stop, "trailing_stop"
                exit_date = str(pd.Timestamp(bar["date"]).date())
                break
    mfe = (max(highs) / entry_open - 1.0) * 100.0 if highs else 0.0
    mae = (min(lows) / entry_open - 1.0) * 100.0 if lows else 0.0
    return exit_price, exit_date, reason, mfe, mae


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
    stop = entry_open * (1.0 - definition.stop_pct / 100.0)
    uses_bracket = definition.exit_policy == "bracket_trailing"
    target = (
        entry_open * (1.0 + definition.target_pct / 100.0)
        if uses_bracket and definition.target_pct > 0
        else None
    )
    peak = entry_open
    trailing_trigger = entry_open * 1.05
    exit_price = closes[end - 1]
    exit_date = date_strs[end - 1]
    reason = "time_stop"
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
            break
        if target is not None and low <= stop and high >= target:
            exit_price, reason = stop, "stop_first_same_bar"
            exit_date = date_strs[idx]
            break
        if low <= stop:
            exit_price, reason = stop, "risk_stop"
            exit_date = date_strs[idx]
            break
        if target is not None and high >= target:
            exit_price, reason = target, "target"
            exit_date = date_strs[idx]
            break
        if high > peak:
            peak = high
        if uses_bracket and peak >= trailing_trigger:
            trailing = peak * 0.93
            if trailing > stop:
                stop = trailing
            if low <= stop:
                exit_price, reason = stop, "trailing_stop"
                exit_date = date_strs[idx]
                break
    mfe = (max_high / entry_open - 1.0) * 100.0 if seen else 0.0
    mae = (min_low / entry_open - 1.0) * 100.0 if seen else 0.0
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
    dates_raw = pd.to_datetime(features["date"])
    dates_ns = dates_raw.to_numpy()
    already_sorted = bool(
        len(sids_raw) <= 1
        or (
            (sids_raw[1:] > sids_raw[:-1])
            | ((sids_raw[1:] == sids_raw[:-1]) & (dates_ns[1:] >= dates_ns[:-1]))
        ).all()
    )
    mask_arrays = {
        strategy_id: resolved_masks[strategy_id].reindex(features.index).fillna(False).to_numpy(dtype=bool)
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
    col_horizon_ret: dict[int, list[float]] = {h: [] for h in HORIZONS}
    col_horizon_exit: dict[int, list[str]] = {h: [] for h in HORIZONS}

    n_total = len(sids_arr)
    boundaries = np.flatnonzero(sids_arr[1:] != sids_arr[:-1]) + 1
    slice_starts = np.concatenate(([0], boundaries)).tolist()
    slice_ends = np.concatenate((boundaries, [n_total])).tolist()

    slip_buy = 1.0 + SLIPPAGE_BPS_PER_SIDE / 10000.0
    slip_sell = 1.0 - SLIPPAGE_BPS_PER_SIDE / 10000.0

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

            for signal_idx in _dedupe_indices(signal_positions, definition.cooldown_days):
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
                previous_close = g_closes[signal_idx]
                if (
                    is_long
                    and entry_open >= previous_close * 1.095
                    and g_highs[entry_idx] == g_lows[entry_idx]
                ):
                    skipped["limit_locked"] += 1
                    continue

                effective_entry = entry_open * slip_buy
                for horizon in HORIZONS:
                    h_idx = signal_idx + horizon
                    exit_close = g_closes[h_idx]
                    if is_avoid:
                        col_horizon_ret[horizon].append(-((exit_close / entry_open - 1.0) * 100.0))
                    else:
                        col_horizon_ret[horizon].append(
                            ((exit_close * slip_sell) / effective_entry - 1.0) * 100.0 - ROUND_TRIP_COST_PCT
                        )
                    col_horizon_exit[horizon].append(g_dates[h_idx])

                prim_end = signal_idx + primary_horizon + 1
                if is_avoid:
                    forward_return = (g_closes[prim_end - 1] / entry_open - 1.0) * 100.0
                    managed_return = -forward_return
                    exit_date = g_dates[prim_end - 1]
                    exit_reason = "avoidance_horizon"
                    mfe = (max(g_highs[entry_idx:prim_end]) / entry_open - 1.0) * 100.0
                    mae = (min(g_lows[entry_idx:prim_end]) / entry_open - 1.0) * 100.0
                else:
                    exit_price, exit_date, exit_reason, mfe, mae = _managed_exit_arrays(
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
                    managed_return = (
                        ((exit_price * slip_sell) / effective_entry - 1.0) * 100.0 - ROUND_TRIP_COST_PCT
                    )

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
    date_column = "exit_date"
    if return_column.startswith("return_") and return_column.endswith("_pct"):
        candidate = f"exit_date_{return_column[len('return_'):-len('_pct')]}"
        if candidate in trades.columns:
            date_column = candidate
    daily = (
        trades.assign(_return=pd.to_numeric(trades[return_column], errors="coerce"))
        .dropna(subset=["_return", date_column])
        .groupby(date_column)["_return"]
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
    effective_pf = (
        profit_factor
        if profit_factor is not None
        else (math.inf if positive_sum > 0 else 0.0)
    )
    avg_return = float(returns.mean())
    if len(returns) >= 100 and years_tested >= 3 and avg_return > 0 and effective_pf >= 1.15 and positive_years / years_tested >= 0.60:
        grade = "A"
    elif len(returns) >= 50 and years_tested >= 2 and avg_return > 0 and effective_pf >= 1.0:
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
    raw_avg = metric.get("avg_return_pct")
    avg_return = -99.0 if raw_avg is None else float(raw_avg)
    raw_wr = metric.get("win_rate_pct")
    win_rate = 0.0 if raw_wr is None else float(raw_wr)
    raw_pf = metric.get("profit_factor")
    if raw_pf is not None:
        profit_factor = float(raw_pf)
    elif avg_return > 0 and win_rate >= 99.99:
        # All-winning sample (zero losing trades) has undefined PF=inf; cap bonus cleanly.
        profit_factor = 3.0
    else:
        profit_factor = 0.0
    raw_dd = metric.get("max_drawdown_pct")
    drawdown = abs(0.0 if raw_dd is None else float(raw_dd))
    return avg_return + (profit_factor - 1.0) * 0.5 + (win_rate - 50.0) * 0.03 - drawdown * 0.01


def _walk_forward_robustness(trades: pd.DataFrame, direction: str) -> dict[str, Any]:
    """Diagnostics on selected test folds only; never an extra selection pass.

    The stress is an explicit per-trade return haircut on top of all standard
    costs, not a claim that observed live slippage is known. Avoidance is not a
    short trade, so it must not receive fabricated trading costs.
    """
    values = pd.to_numeric(trades.get("return_pct", pd.Series(dtype=float)), errors="coerce")
    values = values.replace([np.inf, -np.inf], np.nan).dropna()
    yearly = (
        values.groupby(trades.loc[values.index, "year"]).mean()
        if not values.empty else pd.Series(dtype=float)
    )
    stressed = values - ADDITIONAL_STRESS_COST_PCT if direction == "long" else pd.Series(dtype=float)
    loss = abs(float(stressed[stressed < 0].sum()))
    return {
        "scope": "selected_walk_forward_test_trades",
        "distinct_stocks": int(trades.loc[values.index, "stock_id"].nunique()) if len(values) else 0,
        "test_years": int(len(yearly)),
        "positive_test_years": int((yearly > 0).sum()),
        "worst_test_year_return_pct": _finite(yearly.min() if len(yearly) else None, 3),
        "additional_round_trip_cost_pct": ADDITIONAL_STRESS_COST_PCT if direction == "long" else None,
        "stress_method": "additional_net_return_haircut" if direction == "long" else "not_a_short_trade",
        "stressed_avg_return_pct": _finite(stressed.mean() if len(stressed) else None, 3),
        "stressed_profit_factor": _finite(float(stressed[stressed > 0].sum()) / loss if loss > 0 else None, 3),
        "stressed_win_rate_pct": _finite(float((stressed > 0).mean()) * 100 if len(stressed) else None, 2),
    }


def walk_forward_family(trades: pd.DataFrame, family: str) -> dict[str, Any]:
    family_trades = trades[trades["family"] == family]
    if family_trades.empty:
        direction = next((item.direction for item in STRATEGIES if item.family == family), "long")
        empty_metric = _compact_metric(summarize_trades(pd.DataFrame()))
        return {
            "family": family,
            "direction": direction,
            "status": "insufficient",
            "selections": [],
            "metrics": empty_metric,
            "robustness": _walk_forward_robustness(pd.DataFrame(), direction),
            "horizons": {f"{horizon}d": dict(empty_metric) for horizon in HORIZONS},
        }
    direction = str(family_trades.iloc[0].get("direction") or "long")
    years = sorted(int(year) for year in family_trades["year"].dropna().unique())
    observable_exit = pd.to_datetime(family_trades["exit_date"], errors="coerce")
    selections: list[dict[str, Any]] = []
    test_parts: list[pd.DataFrame] = []
    for test_year in years[1:]:
        # A trade is training evidence only after its exit is observable. A
        # late-December signal that exits in January must not influence the
        # variant selected at the start of that January test year.
        cutoff = pd.Timestamp(year=test_year, month=1, day=1)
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
        "robustness": _walk_forward_robustness(combined, direction),
        "horizons": {
            f"{horizon}d": _compact_metric(
                summarize_trades(combined, f"return_{horizon}d_pct")
            )
            for horizon in HORIZONS
        },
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
    current: list[dict[str, Any]] = []
    for stock_id, original in features.groupby("stock_id", sort=False):
        sid = str(stock_id)
        if not original["date"].is_monotonic_increasing:
            original = original.sort_values("date")
        if original.empty:
            continue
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
            day_ret = _finite(row.get("day_return_pct"), 4)
            if definition.direction == "avoid":
                decision = "avoid_or_reduce"
                chase = "do_not_chase"
                entry_range: list[float] = []
                stop = None
                targets: list[float] = []
                risk_reward = None
            elif definition.family in NEXT_OPEN_RESEARCH_FAMILIES:
                # The tested entry is tomorrow's open, which is not known now.
                # Do not substitute an untested MA20 pullback or fabricate a fill.
                decision = "wait_entry_open"
                chase = "do_not_chase"
                entry_range = []
                stop = None
                targets = []
                risk_reward = None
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
                    if entry_low <= entry_high:
                        decision = "buy_on_confirmation"
                        chase = "chase_allowed"
                    else:
                        # If breakout floor sits above entry_high (e.g. faded below prior60_high),
                        # fall back cleanly to a non-inverted pullback band.
                        decision = "wait_pullback"
                        chase = "pullback_only"
                        centre = ma20 or close * 0.97
                        entry_low, entry_high = centre * 0.99, centre * 1.02
                else:
                    decision = "wait_pullback"
                    chase = "pullback_only"
                    centre = ma20 or close * 0.97
                    entry_low, entry_high = centre * 0.99, centre * 1.02
                if entry_low > entry_high:
                    entry_low, entry_high = entry_high, entry_low
                entry_mid = (entry_low + entry_high) / 2.0
                stop = entry_mid * (1.0 - definition.stop_pct / 100.0)
                targets = (
                    [entry_mid * (1.0 + definition.target_pct / 100.0)]
                    if definition.target_pct > 0
                    else []
                )
                entry_range = [entry_low, entry_high]
                risk_reward = (
                    definition.target_pct / max(definition.stop_pct, 1e-9)
                    if definition.target_pct > 0
                    else None
                )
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
            history_positions = trade_groups.get((sid, definition.id))
            stock_history = trades.iloc[history_positions] if history_positions is not None else trades.iloc[0:0]
            current.append(
                {
                    "stock_id": sid,
                    "name": names.get(sid, ""),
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
                        "valid_bars": 3 if entry_range else 0,
                        "trigger": (
                            "收盤條件成立；回測使用下一交易日開盤。尚無真實成交價，不提供月線掛單價或保證成交；先確認近期籌碼與開盤流動性。"
                            if definition.family in NEXT_OPEN_RESEARCH_FAMILIES else None
                        ),
                    },
                    "research_execution": {
                        "entry_timing": "next_trading_day_open",
                        "holding_sessions": definition.primary_horizon,
                        "stop_pct": definition.stop_pct,
                        "live_fill_verified": False,
                    } if definition.family in NEXT_OPEN_RESEARCH_FAMILIES else None,
                    "exit": {
                        "stop": _finite(stop, 2),
                        "targets": [_finite(value, 2) for value in targets],
                        "time_stop_days": definition.primary_horizon if evidence_gate["actionable"] else None,
                        "trailing_stop_pct": (
                            7.0
                            if evidence_gate["actionable"] and definition.exit_policy == "bracket_trailing"
                            else None
                        ),
                        "policy": definition.exit_policy if evidence_gate["actionable"] else None,
                        "backtest_rule_aligned": True,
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
    trade_groups = (
        trades.groupby(["stock_id", "strategy_id"], sort=False).indices
        if not trades.empty and {"stock_id", "strategy_id"}.issubset(trades.columns)
        else {}
    )
    decisions: list[dict[str, Any]] = []
    for stock_id, group in features.groupby("stock_id", sort=False):
        sid = str(stock_id)
        if not group["date"].is_monotonic_increasing:
            group = group.sort_values("date")
        base_view = (
            market_views[sid]
            if market_views is not None and sid in market_views
            else _market_view(group)
        )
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

        latest = group.iloc[-1]
        trend = str(latest.get("trend_regime") or "range")
        stance = str(market_view.get("stance") or "bearish")
        ret126_pct = _finite(latest.get("ret126_market_pct"), 6)
        close_val = _finite(latest.get("close"), 6)
        ma60_val = _finite(latest.get("ma60"), 6)
        ma20_gap_val = _finite(latest.get("ma20_gap_pct"), 6)
        if stance == "bearish":
            family = "distribution_warning"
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
                "regime": "unknown" if quality_quarantined else str(latest.get("regime") or "unknown"),
                "decision": "wait_for_signal",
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
    """Overlay recent chip rules without pretending they have long-horizon history."""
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
            "coverage_note": "近期分點與 TDCC 疊加確認；不屬於多年技術回測樣本",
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
        if item.get("decision") in {"buy_on_confirmation", "wait_pullback", "wait_entry_open"} and not (available == 3 and passed == 3):
            item["decision"] = "wait_chip_confirmation"
            item["chase"] = "do_not_chase"
            item["entry"] = {
                **(item.get("entry") or {}),
                "range": [],
                "valid_bars": 0,
            }
            item["exit"] = {
                **(item.get("exit") or {}),
                "stop": None,
                "targets": [],
                "time_stop_days": None,
                "trailing_stop_pct": None,
                "policy": None,
            }
            item["risk_reward"] = None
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
    start = as_of - timedelta(days=365 * 10 + 180)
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
    raw = pd.read_sql_query(
        query,
        db.connection(),
        params={"start": start.isoformat(), "end": as_of.isoformat()},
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
    variants = [_variant_payload(trades, definition, as_of) for definition in STRATEGIES]
    families = {definition.family for definition in STRATEGIES}
    family_payloads = {family: walk_forward_family(trades, family) for family in sorted(families)}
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
    from sqlalchemy import inspect as sa_inspect
    from backend.services.industry_taxonomy import load_stock_segments

    curated_themes = {
        str(stock_id): list((payload or {}).get("themes") or [])
        for stock_id, payload in (load_stock_segments().get("stocks") or {}).items()
    }
    profile_cache: dict[str, dict[str, Any]] = {}
    try:
        bind = db.get_bind()
        if bind is not None and sa_inspect(bind).has_table("company_profile_cache"):
            profile_rows = db.execute(
                text("SELECT stock_id, payload_json FROM company_profile_cache")
            ).fetchall()
            for row in profile_rows:
                if not row or not row[0]:
                    continue
                try:
                    parsed = json.loads(str(row[1] or "{}"))
                except Exception:
                    parsed = {}
                if isinstance(parsed, dict):
                    profile_cache[str(row[0])] = parsed
    except Exception:
        profile_cache = {}
    themes_by_stock = {
        stock_id: list((payload or {}).get("themes") or curated_themes.get(stock_id) or [])
        for stock_id, payload in profile_cache.items()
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
    bars_per_stock = features.groupby("stock_id").size()
    latest_research_rows = (
        features.sort_values(["stock_id", "date"])
        .groupby("stock_id", sort=False)
        .tail(1)
    )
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
                "bracket_trailing": "predeclared stop and target; after +5% MFE a 7% peak trailing stop may tighten risk",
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
                "rule": "all_three_required_before_long_entry",
                "factors": ["broker_branch_5d_net_buy", "tdcc_small_accounts_decrease", "tdcc_total_accounts_decrease"],
                "history_boundary": "recent overlay only; excluded from long-horizon technical metrics",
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
