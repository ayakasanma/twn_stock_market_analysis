from __future__ import annotations

from datetime import date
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

        streak_side = None
        streak = 0
        for d in reversed(ordered_dates):
            net = values.get(d, 0.0)
            side = "buy" if net > 0 else "sell" if net < 0 else None
            if side is None:
                if streak:
                    break
                continue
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


def chip_conclusion(
    chip: dict[str, Any],
    institutional: dict[str, Any],
    key_branches: dict[str, Any],
) -> dict[str, Any]:
    score = 0.0
    reasons: list[str] = []
    by_id = {row.get("id"): row for row in institutional.get("institutions") or []}
    for institution_id, weight in (("Foreign_Investor", 0.7), ("Investment_Trust", 1.0), ("Dealer_Self", 0.3)):
        row = by_id.get(institution_id) or {}
        ratio = row.get("net_5d_volume_pct")
        if ratio is None:
            continue
        contribution = max(-2.0, min(2.0, float(ratio))) * weight
        score += contribution
    trust = by_id.get("Investment_Trust") or {}
    if float(trust.get("net_5d_volume_pct") or 0.0) >= 1.0:
        reasons.append("投信近 5 日加碼")
    elif float(trust.get("net_5d_volume_pct") or 0.0) <= -1.0:
        reasons.append("投信近 5 日調節")

    custodian_change = chip.get("custodian_change_rate_pct")
    if custodian_change is not None:
        if float(custodian_change) <= -0.5:
            score += 0.8
            reasons.append("集保戶數下降偏集中")
        elif float(custodian_change) >= 1.0:
            score -= 0.8
            reasons.append("集保戶數增加偏分散")

    recent_key = [row for row in key_branches.get("branches") or [] if row.get("is_key")]
    key_net = sum(float(row.get("recent_5d_net") or 0.0) for row in recent_key[:5])
    if key_net > 0:
        score += 0.8
        reasons.append("高可靠分點近 5 日偏買")
    elif key_net < 0:
        score -= 0.8
        reasons.append("高可靠分點近 5 日偏賣")

    negative_signals = [row for row in institutional.get("signals") or [] if row.get("tone") == "negative"]
    positive_signals = [row for row in institutional.get("signals") or [] if row.get("tone") == "positive"]
    score += min(1.0, len(positive_signals) * 0.5)
    score -= min(1.0, len(negative_signals) * 0.5)

    if score >= 2.0:
        label, level = "偏多籌碼", "good"
    elif score <= -2.0:
        label, level = "偏空籌碼", "bad"
    else:
        label, level = "中性籌碼", "neutral"
    return {
        "score": round(score, 2),
        "level": level,
        "label": label,
        "reason": "、".join(reasons[:4]) or "法人、集保與高可靠分點尚未形成一致方向",
        "method": "5 日法人強度 + 集保集中度 + 高可靠分點近期動向",
    }
