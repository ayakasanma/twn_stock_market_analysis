"""Precomputed, explainable entry signals for watchlists and the static site."""
from __future__ import annotations

import json
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.services.branch_classifier import key_branch_stocks
from backend.services.sql_compat import FOUR_DIGIT_STOCK_SQL
from backend.services.stock_theme import compose_hot_tags, infer_precise_group, normalize_industry


_VALUATION_SCORE = {
    "特價": 20.0,
    "便宜": 16.0,
    "合理": 8.0,
    "偏高": 1.0,
    "昂貴": -6.0,
    "瘋狂": -12.0,
}


def _to_date(value: Any) -> date | None:
    if isinstance(value, date):
        return value
    if value:
        try:
            return datetime.fromisoformat(str(value)[:10]).date()
        except ValueError:
            return None
    return None


def _latest_kline_date(db: Session) -> date | None:
    row = db.execute(text("SELECT MAX(date) FROM kline_technical")).fetchone()
    return _to_date(row[0] if row else None)


def _parse_tags(value: Any) -> list[str]:
    try:
        tags = json.loads(str(value or "[]"))
    except Exception:
        tags = []
    return [str(x).strip() for x in tags if str(x).strip()] if isinstance(tags, list) else []


def _entry_plan(close: float, ma20: float | None, score: float, day_chg: float | None) -> dict[str, Any]:
    pullback = 0.985
    if day_chg is not None and day_chg >= 4.5:
        pullback = 0.965
    elif ma20 and close > ma20 * 1.08:
        pullback = 0.970
    first = round(close * pullback, 2)
    second = round(close * min(pullback - 0.02, 0.99), 2)
    third = round(close * min(pullback - 0.04, 0.98), 2)
    stop = round(min(close * 0.94, ma20 * 0.97) if ma20 and ma20 > 0 else close * 0.94, 2)
    if score >= 74:
        weights = [30, 30, 40]
    elif score >= 62:
        weights = [25, 25, 50]
    else:
        weights = [15, 20, 65]
    return {
        "buy_range": [min(first, second), max(first, second)],
        "tranches": [
            {"label": "第一筆", "weight_pct": weights[0], "limit_price": first},
            {"label": "第二筆", "weight_pct": weights[1], "limit_price": second},
            {"label": "第三筆", "weight_pct": weights[2], "limit_price": third},
        ],
        "risk_stop": stop,
    }


def build_entry_signals(
    db: Session,
    *,
    stock_ids: list[str] | None = None,
    as_of: date | None = None,
    limit: int = 5000,
) -> dict[str, Any]:
    """Score entries with valuation, price location, chips and branch coverage.

    A missing branch history is disclosed rather than treated as a failing score,
    so a static watchlist remains useful while the scheduled backfill grows.
    """
    as_of = as_of or _latest_kline_date(db) or date.today()
    requested = list(dict.fromkeys(str(x).strip() for x in (stock_ids or []) if str(x).strip()))
    if requested:
        placeholders = ",".join(f":sid{i}" for i in range(len(requested)))
        base_rows = db.execute(
            text(
                f"""
                SELECT stock_id, name, industry FROM stock_basic
                WHERE stock_id IN ({placeholders})
                """
            ),
            {f"sid{i}": sid for i, sid in enumerate(requested)},
        ).fetchall()
    else:
        base_rows = db.execute(
            text(
                f"""
                SELECT stock_id, name, industry FROM stock_basic
                WHERE {FOUR_DIGIT_STOCK_SQL}
                ORDER BY stock_id
                """
            )
        ).fetchall()
    stock_map = {
        str(r[0]): {"name": str(r[1] or ""), "industry": normalize_industry(str(r[2] or "未知"))}
        for r in base_rows
        if r and r[0]
    }
    ids = list(stock_map)
    if not ids:
        return {"as_of": str(as_of), "count": 0, "items": []}

    start = as_of - timedelta(days=70)
    k_rows = db.execute(
        text(
            """
            SELECT date, stock_id, close, volume, ma20, ma20_slope_pct
            FROM kline_technical
            WHERE date >= :start AND date <= :as_of
            ORDER BY stock_id, date
            """
        ),
        {"start": str(start), "as_of": str(as_of)},
    ).fetchall()
    kline_map: dict[str, list[dict[str, Any]]] = defaultdict(list)
    allowed = set(ids)
    for row in k_rows:
        sid = str(row[1])
        if sid not in allowed or row[2] is None:
            continue
        kline_map[sid].append(
            {
                "date": str(row[0]),
                "close": float(row[2]),
                "volume": int(row[3] or 0),
                "ma20": float(row[4]) if row[4] is not None else None,
                "ma20_slope_pct": float(row[5]) if row[5] is not None else None,
            }
        )

    theme_rows = db.execute(
        text("SELECT stock_id, precise_group, hot_tags FROM stock_theme_cache")
    ).fetchall()
    theme_map = {
        str(r[0]): {"precise_group": str(r[1] or ""), "hot_tags": _parse_tags(r[2])}
        for r in theme_rows
        if r and r[0]
    }
    valuation_rows = db.execute(text("SELECT * FROM valuation_snapshot")).fetchall()
    valuation_map = {str(r._mapping["stock_id"]): dict(r._mapping) for r in valuation_rows}

    inst_rows = db.execute(
        text(
            """
            SELECT stock_id, SUM(buy) - SUM(sell) AS net
            FROM institutional_daily
            WHERE date > :start AND date <= :as_of
            GROUP BY stock_id
            """
        ),
        {"start": str(as_of - timedelta(days=8)), "as_of": str(as_of)},
    ).fetchall()
    institution_map = {str(r[0]): float(r[1] or 0) for r in inst_rows}

    etf_rows = db.execute(
        text(
            """
            SELECT stock_id, COUNT(DISTINCT etf_id)
            FROM etf_holdings
            WHERE date = (SELECT MAX(date) FROM etf_holdings)
            GROUP BY stock_id
            """
        )
    ).fetchall()
    etf_map = {str(r[0]): int(r[1] or 0) for r in etf_rows}

    branch_days_rows = db.execute(
        text(
            """
            SELECT stock_id, COUNT(DISTINCT date)
            FROM daily_chip
            WHERE date >= :start AND date <= :as_of
            GROUP BY stock_id
            """
        ),
        {"start": str(as_of - timedelta(days=90)), "as_of": str(as_of)},
    ).fetchall()
    branch_days = {str(r[0]): int(r[1] or 0) for r in branch_days_rows}
    try:
        branch_map = {
            str(row["stock_id"]): row
            for row in key_branch_stocks(db, as_of, lookback=10, min_total_net=50, min_concentration=0.25, limit=500)
        }
    except Exception:
        branch_map = {}

    out: list[dict[str, Any]] = []
    for sid in ids:
        bars = kline_map.get(sid) or []
        if len(bars) < 2:
            continue
        last = bars[-1]
        close = float(last["close"])
        previous = float(bars[-2]["close"])
        day_chg = (close / previous - 1.0) * 100.0 if previous > 0 else None
        ma20 = last.get("ma20")
        if ma20 is None and len(bars) >= 20:
            ma20 = sum(float(x["close"]) for x in bars[-20:]) / 20.0
        ma_gap = (close / ma20 - 1.0) * 100.0 if ma20 and ma20 > 0 else None
        prev_volumes = [int(x.get("volume") or 0) for x in bars[-21:-1] if int(x.get("volume") or 0) > 0]
        avg_volume = sum(prev_volumes) / len(prev_volumes) if prev_volumes else None
        volume_ratio = (int(last.get("volume") or 0) / avg_volume) if avg_volume else None

        technical_score = 0.0
        reasons: list[str] = []
        risks: list[str] = []
        if ma_gap is not None:
            if -3.0 <= ma_gap <= 4.0:
                technical_score += 14.0
                reasons.append(f"價格接近 MA20（{ma_gap:+.1f}%）")
            elif -7.0 <= ma_gap < -3.0:
                technical_score += 7.0
            elif 4.0 < ma_gap <= 8.0:
                technical_score += 6.0
            elif ma_gap > 8.0:
                technical_score -= 7.0
                risks.append("MA20 乖離過大")
            else:
                technical_score -= 4.0
                risks.append("價格仍低於 MA20，等待止跌")
        else:
            risks.append("MA20 資料不足")
        if (last.get("ma20_slope_pct") or 0) > 0:
            technical_score += 4.0
        elif ma20 and close < ma20:
            technical_score -= 2.0
        if day_chg is not None:
            if -3.0 <= day_chg <= 2.5:
                technical_score += 5.0
            elif day_chg >= 4.5:
                technical_score -= 7.0
                risks.append("當日長紅，避免追價")
            elif day_chg <= -6.0:
                technical_score -= 5.0
                risks.append("當日重挫，等待止跌確認")
        if volume_ratio is not None:
            if 0.8 <= volume_ratio <= 2.5:
                technical_score += 4.0
            elif volume_ratio > 3.0:
                technical_score -= 3.0
                risks.append("量能異常放大")
            elif volume_ratio < 0.4:
                technical_score -= 2.0
                risks.append("量能偏低")

        valuation = valuation_map.get(sid, {})
        tier = str(valuation.get("tier") or "未知")
        valuation_score = _VALUATION_SCORE.get(tier, 0.0)
        if tier in {"特價", "便宜"}:
            reasons.append(f"前瞻估值為{tier}")
        elif tier in {"昂貴", "瘋狂"}:
            risks.append(f"前瞻估值為{tier}")
        if valuation.get("status") != "ok":
            risks.append("估值資料尚未完整")

        chip_score = 0.0
        inst_net = institution_map.get(sid, 0.0)
        if inst_net > 0:
            chip_score += 6.0
            reasons.append("近 8 日法人淨買")
        elif inst_net < 0:
            chip_score -= 6.0
            risks.append("近 8 日法人偏賣")
        etf_count = etf_map.get(sid, 0)
        if etf_count:
            chip_score += min(3.0, float(etf_count))

        branch = branch_map.get(sid)
        branch_score = 0.0
        coverage_days = branch_days.get(sid, 0)
        if branch:
            branch_score += min(18.0, float(branch.get("key_score") or 0.0) * 0.20)
            if branch.get("next_day_risk"):
                branch_score -= 8.0
                risks.append("主導分點偏隔日沖")
            else:
                reasons.append("關鍵分點未由隔日沖主導")
        if coverage_days < 10:
            risks.append("分點歷史仍在累積")

        setup_score = round(max(0.0, min(100.0, 45.0 + technical_score + valuation_score + chip_score + branch_score)), 2)
        if setup_score >= 74 and tier in {"特價", "便宜", "合理"}:
            action = "分三批建倉"
        elif setup_score >= 62:
            action = "分兩批建倉"
        elif setup_score >= 52:
            action = "少量試單"
        else:
            action = "等待回檔／確認"

        meta = stock_map[sid]
        theme = theme_map.get(sid, {})
        precise_group = theme.get("precise_group") or infer_precise_group(sid, meta["industry"], meta["name"])
        tags = theme.get("hot_tags") or compose_hot_tags(
            stock_id=sid,
            stock_name=meta["name"],
            industry=meta["industry"],
            precise_group=precise_group,
            tech_breakout_ok=setup_score >= 62,
        )
        plan = _entry_plan(close, ma20, setup_score, day_chg)
        out.append(
            {
                "stock_id": sid,
                "name": meta["name"],
                "industry": meta["industry"],
                "precise_group": precise_group,
                "hot_tags": tags,
                "as_of": last["date"],
                "close": close,
                "ma20": round(ma20, 2) if ma20 is not None else None,
                "ma20_gap_pct": round(ma_gap, 2) if ma_gap is not None else None,
                "day_chg_pct": round(day_chg, 2) if day_chg is not None else None,
                "volume_ratio": round(volume_ratio, 2) if volume_ratio is not None else None,
                "valuation_tier": tier,
                "cycle_tier": valuation.get("cycle_tier"),
                "forecast_eps": valuation.get("forecast_eps"),
                "forecast_high_eps": valuation.get("forecast_high_eps"),
                "forecast_confidence": valuation.get("forecast_confidence"),
                "setup_score": setup_score,
                "action": action,
                "score_breakdown": {
                    "valuation": round(valuation_score, 1),
                    "technical": round(technical_score, 1),
                    "chips": round(chip_score, 1),
                    "branch": round(branch_score, 1),
                },
                "entry_plan": plan,
                "suggest_buy_range": plan["buy_range"],
                "suggest_stop_loss": plan["risk_stop"],
                "institutional_net_8d": round(inst_net, 0),
                "etf_holders": etf_count,
                "branch_coverage_days": coverage_days,
                "key_branch": branch,
                "reasons": list(dict.fromkeys(reasons))[:4],
                "risk_flags": list(dict.fromkeys(risks))[:4],
            }
        )

    out.sort(key=lambda x: (x["setup_score"], x["valuation_tier"] in {"特價", "便宜"}), reverse=True)
    return {
        "as_of": str(as_of),
        "count": len(out[: max(1, min(limit, 5000))]),
        "model": "valuation+price-location+chips+branch-v2",
        "items": out[: max(1, min(limit, 5000))],
    }
