from __future__ import annotations

from datetime import date
import math
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session


INSTITUTION_LABELS = {
    "Foreign_Investor": "外資",
    "Investment_Trust": "投信",
    "Dealer_Self": "自營商自行買賣",
    "Dealer_Hedging": "自營商避險",
}


def _round(value: float | None, digits: int = 2) -> float | None:
    return round(float(value), digits) if value is not None else None


def institutional_behavior_summary(
    db: Session,
    stock_id: str,
    as_of: date,
    trading_days: int = 40,
    *,
    bars: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    window_n = max(20, min(trading_days, 80))
    as_of_s = as_of.isoformat() if isinstance(as_of, date) else str(as_of)
    if bars is not None:
        filtered_bars = [
            b
            for b in bars
            if str(b.get("date") or "")[:10] <= as_of_s
            and b.get("close") is not None
            and float(b.get("close") or 0) > 0
            and int(b.get("volume") or 0) > 0
        ]
        kline_rows = [
            (str(b["date"])[:10], b["close"], b.get("volume"))
            for b in reversed(filtered_bars[-window_n:])
        ]
    else:
        kline_rows = db.execute(
            text(
                """
                SELECT date, close, volume
                FROM kline_technical
                WHERE stock_id=:sid AND date<=:as_of
                  AND open IS NOT NULL AND high IS NOT NULL
                  AND low IS NOT NULL AND close IS NOT NULL
                  AND volume IS NOT NULL
                  AND open > 0 AND high > 0 AND low > 0 AND close > 0
                  AND volume > 0
                ORDER BY date DESC LIMIT :n
                """
            ),
            {"sid": stock_id, "as_of": as_of_s, "n": window_n},
        ).fetchall()
    if not kline_rows:
        return {"stock_id": stock_id, "as_of": as_of_s, "institutions": [], "signals": []}

    ordered_dates = [str(row[0]) for row in reversed(kline_rows)]
    date_set = set(ordered_dates)
    close_by_date = {str(row[0]): float(row[1]) for row in kline_rows if row[1] is not None}
    volume_by_date = {str(row[0]): float(row[2] or 0) for row in kline_rows}
    current_close = close_by_date.get(ordered_dates[-1])

    rows = db.execute(
        text(
            """
            SELECT date, name, buy, sell
            FROM institutional_daily
            WHERE stock_id=:sid AND date BETWEEN :start AND :end
            ORDER BY date
            """
        ),
        {"sid": stock_id, "start": ordered_dates[0], "end": ordered_dates[-1]},
    ).fetchall()
    grouped: dict[str, dict[str, float]] = {}
    for row in rows:
        d = str(row[0])
        if d not in date_set:
            continue
        grouped.setdefault(str(row[1]), {})[d] = (float(row[2] or 0) - float(row[3] or 0)) / 1000.0

    last5 = ordered_dates[-5:]
    last20 = ordered_dates[-20:]
    prior20 = ordered_dates[-25:-5]
    volume_5d = sum(volume_by_date.get(d, 0.0) for d in last5)
    volume_20d = sum(volume_by_date.get(d, 0.0) for d in last20)
    institutions: list[dict[str, Any]] = []

    for key in INSTITUTION_LABELS:
        values = grouped.get(key, {})
        net_1d = values.get(ordered_dates[-1], 0.0)
        net_5d = sum(values.get(d, 0.0) for d in last5)
        net_20d = sum(values.get(d, 0.0) for d in last20)
        prior_20d = sum(values.get(d, 0.0) for d in prior20)
        buy_days_5d = sum(1 for d in last5 if values.get(d, 0.0) > 0)
        sell_days_5d = sum(1 for d in last5 if values.get(d, 0.0) < 0)
        ratio_5d = net_5d / volume_5d * 100.0 if volume_5d > 0 else None
        ratio_20d = net_20d / volume_20d * 100.0 if volume_20d > 0 else None

        weighted_cost_n = 0.0
        weighted_cost_d = 0.0
        for d in last20:
            net = values.get(d, 0.0)
            close = close_by_date.get(d)
            if net > 0 and close:
                weighted_cost_n += close * net
                weighted_cost_d += net
        estimated_cost = weighted_cost_n / weighted_cost_d if weighted_cost_d > 0 else None
        price_vs_cost = (
            (current_close - estimated_cost) / estimated_cost * 100.0
            if current_close is not None and estimated_cost
            else None
        )

        # Streak must be anchored to the latest trading session: a zero-net latest day
        # ends any prior streak instead of skipping back weeks to an old streak.
        streak_side = None
        streak = 0
        for d in reversed(ordered_dates):
            net = values.get(d, 0.0)
            side = "buy" if net > 0 else "sell" if net < 0 else None
            if side is None:
                break
            if streak_side is None:
                streak_side = side
            if side != streak_side:
                break
            streak += 1

        institutions.append(
            {
                "id": key,
                "label": INSTITUTION_LABELS[key],
                "net_1d_lots": _round(net_1d, 0),
                "net_5d_lots": _round(net_5d, 0),
                "net_20d_lots": _round(net_20d, 0),
                "prior_20d_lots": _round(prior_20d, 0),
                "net_5d_volume_pct": _round(ratio_5d),
                "net_20d_volume_pct": _round(ratio_20d),
                "buy_days_5d": buy_days_5d,
                "sell_days_5d": sell_days_5d,
                "streak_side": streak_side,
                "streak_days": streak,
                "estimated_buy_cost": _round(estimated_cost),
                "price_vs_cost_pct": _round(price_vs_cost),
                "has_data": bool(values),
            }
        )

    by_id = {row["id"]: row for row in institutions}
    trust = by_id.get("Investment_Trust", {})
    foreign = by_id.get("Foreign_Investor", {})
    signals: list[dict[str, str]] = []

    trust_ratio = float(trust.get("net_5d_volume_pct") or 0.0)
    trust_net5 = float(trust.get("net_5d_lots") or 0.0)
    trust_prior = float(trust.get("prior_20d_lots") or 0.0)
    trust_price_cost = trust.get("price_vs_cost_pct")
    quarter_end_window = as_of.month in {3, 6, 9, 12} and as_of.day >= 15
    if trust_ratio >= 1.0 and int(trust.get("buy_days_5d") or 0) >= 3:
        signals.append(
            {
                "tone": "positive",
                "title": "投信積極加碼" if not quarter_end_window else "投信作帳窗口積極加碼",
                "detail": f"近 5 日買超 {trust_net5:,.0f} 張，佔同期成交量 {trust_ratio:.2f}% 。",
            }
        )
    if (
        trust_ratio <= -1.5
        and trust_prior > 0
        and trust_price_cost is not None
        and float(trust_price_cost) <= -2.0
    ):
        signals.append(
            {
                "tone": "negative",
                "title": "投信疑似認賠賣壓",
                "detail": "前段曾累積買超，但目前股價低於近 20 日推估買進成本且近 5 日明顯賣超，短線承壓。",
            }
        )
    elif trust_ratio <= -1.0:
        signals.append(
            {
                "tone": "negative",
                "title": "投信連續調節",
                "detail": f"近 5 日賣超 {abs(trust_net5):,.0f} 張，需觀察是否延續。",
            }
        )

    foreign_ratio = float(foreign.get("net_5d_volume_pct") or 0.0)
    if foreign_ratio >= 2.0:
        signals.append({"tone": "positive", "title": "外資明顯加碼", "detail": f"近 5 日淨買佔成交量 {foreign_ratio:.2f}% 。"})
    elif foreign_ratio <= -2.0:
        signals.append({"tone": "negative", "title": "外資賣壓偏重", "detail": f"近 5 日淨賣佔成交量 {abs(foreign_ratio):.2f}% 。"})

    return {
        "stock_id": stock_id,
        "as_of": ordered_dates[-1],
        "current_close": current_close,
        "institutions": institutions,
        "signals": signals,
        "unit": "lots",
        "method_note": "法人股數換算為張；成本以近 20 日法人淨買日收盤價加權估算。",
    }


def _finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        fv = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return fv if math.isfinite(fv) else None


def _clip_pct(value: Any, bound: float = 15.0) -> float | None:
    fv = _finite_float(value)
    if fv is None:
        return None
    return max(-bound, min(bound, fv))


def chip_conclusion(
    chip: dict[str, Any],
    institutional: dict[str, Any],
    key_branches: dict[str, Any],
) -> dict[str, Any]:
    """Synthesize a calibrated 5–20d capital-flow chip conclusion.

    - Uses ±15% clamped Foreign + Investment Trust 5d/20d volume-normalized flow
      (eliminating the old ±2% saturation and removing signal double-counting).
    - Assigns 0.0 weight to Dealer_Self (empirically negative forward IC).
    - Guards against stale TDCC snapshots (``tdcc_stale=True`` contributes 0.0)
      and uses symmetric TDCC concentration thresholds (±0.75%).
    - Integrates de-biased 5d ``recent_battle`` score gap (or volume-scaled top-key
      net fallback) instead of a binary sign step.
    """
    score = 0.0
    reasons: list[str] = []
    by_id = {row.get("id"): row for row in institutional.get("institutions") or []}

    # Foreign & Trust 5d + 20d blend (Dealer_Self weight intentionally 0.0).
    for institution_id, weight, w5, w20 in (
        ("Foreign_Investor", 0.7, 0.40, 0.60),
        ("Investment_Trust", 1.0, 0.35, 0.65),
        ("Dealer_Self", 0.0, 0.50, 0.50),
    ):
        if weight <= 0.0:
            continue
        row = by_id.get(institution_id) or {}
        r5 = _clip_pct(row.get("net_5d_volume_pct"), 15.0)
        r20 = _clip_pct(row.get("net_20d_volume_pct"), 15.0)
        if r5 is not None and r20 is not None:
            blended_pct = w5 * r5 + w20 * r20
        elif r20 is not None:
            blended_pct = r20
        elif r5 is not None:
            blended_pct = r5
        else:
            continue
        # Scale ±15% linearly to ±3.0 raw units before weighting (5% -> 1.0).
        score += (blended_pct / 5.0) * weight

    foreign = by_id.get("Foreign_Investor") or {}
    f_r5 = _clip_pct(foreign.get("net_5d_volume_pct"), 15.0)
    f_r20 = _clip_pct(foreign.get("net_20d_volume_pct"), 15.0)
    f_eff = (0.40 * f_r5 + 0.60 * f_r20) if (f_r5 is not None and f_r20 is not None) else (f_r20 if f_r20 is not None else f_r5)
    if f_eff is not None:
        if f_eff >= 3.0:
            reasons.append("外資 5/20 日買盤偏強")
        elif f_eff <= -3.0:
            reasons.append("外資 5/20 日賣壓偏重")

    trust = by_id.get("Investment_Trust") or {}
    t_r5 = _clip_pct(trust.get("net_5d_volume_pct"), 15.0)
    t_r20 = _clip_pct(trust.get("net_20d_volume_pct"), 15.0)
    t_eff = (0.35 * t_r5 + 0.65 * t_r20) if (t_r5 is not None and t_r20 is not None) else (t_r20 if t_r20 is not None else t_r5)
    if t_eff is not None:
        if t_eff >= 1.5:
            reasons.append("投信 5/20 日持續加碼")
        elif t_eff <= -1.5:
            reasons.append("投信 5/20 日持續調節")

    cust_meta = chip.get("custodian") if isinstance(chip.get("custodian"), dict) else {}
    tdcc_stale = bool(chip.get("custodian_stale") or cust_meta.get("tdcc_stale"))
    cval = None if tdcc_stale else _finite_float(chip.get("custodian_change_rate_pct"))
    if cval is not None:
        if cval <= -0.75:
            score += 0.8
            reasons.append("集保戶數下降偏集中")
        elif cval >= 0.75:
            score -= 0.8
            reasons.append("集保戶數增加偏分散")

    battle = key_branches.get("recent_battle") if isinstance(key_branches, dict) else None
    used_battle = False
    if isinstance(battle, dict) and int(battle.get("coverage_days") or 0) >= 3:
        winner = battle.get("winner")
        buyers_raw = (battle.get("buyers") or {}).get("score") if isinstance(battle.get("buyers"), dict) else None
        sellers_raw = (battle.get("sellers") or {}).get("score") if isinstance(battle.get("sellers"), dict) else None
        buyers_s = _finite_float(buyers_raw)
        sellers_s = _finite_float(sellers_raw)
        if winner in {"buyers", "sellers", "balanced"} and buyers_s is not None and sellers_s is not None:
            battle_diff = buyers_s - sellers_s
            if math.isfinite(battle_diff):
                score += max(-1.2, min(1.2, battle_diff / 15.0))
                used_battle = True
                if winner == "buyers":
                    reasons.append("近 5 日分點買方占優")
                elif winner == "sellers":
                    reasons.append("近 5 日分點賣方占優")

    if not used_battle:
        recent_key = [row for row in (key_branches.get("branches") or []) if isinstance(row, dict) and row.get("is_key")]
        if recent_key:
            key_vals = [
                v for row in recent_key[:5]
                if (v := _finite_float(row.get("recent_5d_net"))) is not None
            ]
            key_net = sum(key_vals) if key_vals else 0.0
            if math.isfinite(key_net) and key_net != 0.0:
                scaled = max(-0.8, min(0.8, key_net / 250.0 * 0.8))
                score += scaled
                if scaled >= 0.2:
                    reasons.append("高可靠分點近 5 日偏買")
                elif scaled <= -0.2:
                    reasons.append("高可靠分點近 5 日偏賣")

    if not math.isfinite(score):
        score = 0.0
    if score >= 1.5:
        label, level = "偏多籌碼", "good"
    elif score <= -1.5:
        label, level = "偏空籌碼", "bad"
    else:
        label, level = "中性籌碼", "neutral"
    return {
        "score": round(score, 2),
        "level": level,
        "label": label,
        "reason": "、".join(reasons[:4]) or "法人、集保與分點攻防尚未形成一致方向",
        "method": "5/20 日外資投信強度（±15% 去極值）+ 有效集保集中度 + 近 5 日分點攻防",
        "horizon_label": "5–20日籌碼資金流",
        "tdcc_stale": tdcc_stale,
    }
