"""Precomputed, explainable entry signals for watchlists and the static site."""
from __future__ import annotations

import json
import math
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import bindparam, text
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

_NON_ACTIONABLE_PRICE_DECISIONS = {
    "wait_entry_open",
    "avoid_or_reduce",
    "wait_backtest_evidence",
    "wait_chip_confirmation",
    "wait_for_signal",
    "wait_integrated_confirmation",
}


def _to_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if value:
        try:
            return datetime.fromisoformat(str(value)[:10]).date()
        except ValueError:
            return None
    return None


def _kline_ohlc_cols(db: Session) -> tuple[str, ...]:
    """Return which of (open, high, low) exist on kline_technical for minimal-schema compatibility."""
    try:
        cols = {
            str(row[1]).lower()
            for row in db.execute(text("PRAGMA table_info(kline_technical)")).fetchall()
            if row and len(row) > 1 and row[1]
        }
    except Exception:
        return ()
    return tuple(c for c in ("open", "high", "low") if c in cols)


def _kline_ohlc_positive_clause(ohlc_cols: tuple[str, ...]) -> str:
    if not ohlc_cols:
        return ""
    return " " + " ".join(
        f"AND {col} IS NOT NULL AND typeof({col}) IN ('integer', 'real') AND {col} > 0 AND {col} < 9e999"
        for col in ohlc_cols
    )


def _safe_finite_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool) or (
        type(val).__name__ in ("bool", "bool_") and getattr(type(val), "__module__", "") == "numpy"
    ):
        return None
    try:
        out = float(val)
    except (TypeError, ValueError, OverflowError):
        return None
    return out if math.isfinite(out) else None


def _sanitize_json_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _sanitize_json_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_json_value(v) for v in value]
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    return value


def _latest_kline_date(db: Session) -> date | None:
    ohlc_clause = _kline_ohlc_positive_clause(_kline_ohlc_cols(db))
    rows = db.execute(
        text(
            f"""
            SELECT DISTINCT date FROM kline_technical
            WHERE date IS NOT NULL
              AND typeof(date) = 'text'
              AND date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*'
              AND close IS NOT NULL AND typeof(close) IN ('integer', 'real') AND close > 0 AND close < 9e999
              AND volume IS NOT NULL AND typeof(volume) IN ('integer', 'real') AND volume > 0 AND volume < 9e999{ohlc_clause}
            ORDER BY date DESC
            """
        )
    ).fetchall()
    for row in rows:
        if not row or row[0] is None or isinstance(row[0], (bytes, bytearray)):
            continue
        raw_s = str(row[0]).strip()[:10]
        if len(raw_s) != 10 or raw_s[4] != "-" or raw_s[7] != "-":
            continue
        try:
            return date.fromisoformat(raw_s)
        except (TypeError, ValueError, OverflowError):
            continue
    return None


def _parse_tags(value: Any) -> list[str]:
    try:
        tags = json.loads(str(value or "[]"))
    except Exception:
        tags = []
    return [str(x).strip() for x in tags if str(x).strip()] if isinstance(tags, list) else []


def _entry_plan(close: float, ma20: float | None, score: float, day_chg: float | None) -> dict[str, Any]:
    pullback = 0.985
    if day_chg is not None and math.isfinite(day_chg) and day_chg >= 4.5:
        pullback = 0.965
    elif ma20 is not None and math.isfinite(ma20) and ma20 > 0.0:
        ratio = close / ma20
        if math.isfinite(ratio) and ratio > 1.08:
            pullback = 0.970
    first_raw = close * pullback
    second_raw = close * min(pullback - 0.02, 0.99)
    third_raw = close * min(pullback - 0.04, 0.98)
    first = round(first_raw, 2) if math.isfinite(first_raw) else round(close, 2)
    second = round(second_raw, 2) if math.isfinite(second_raw) else first
    third = round(third_raw, 2) if math.isfinite(third_raw) else second
    stop_raw = min(close * 0.94, ma20 * 0.97) if (ma20 is not None and math.isfinite(ma20) and ma20 > 0.0) else close * 0.94
    stop = round(stop_raw, 2) if math.isfinite(stop_raw) else None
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


def _reconcile_tranches(plan: dict[str, Any]) -> None:
    """Keep tranche limit prices coherent with overridden buy_range and above risk_stop."""
    buy_range = plan.get("buy_range") or []
    tranches = plan.get("tranches") or []
    if len(buy_range) != 2 or len(tranches) < 3:
        return
    b0 = _safe_finite_float(buy_range[0])
    b1 = _safe_finite_float(buy_range[1])
    if b0 is None or b1 is None:
        return
    low = min(b0, b1)
    high = max(b0, b1)
    stop_f = _safe_finite_float(plan.get("risk_stop"))
    if stop_f is not None and stop_f > 0.0:
        floor_raw = stop_f * 1.005
        floor = round(floor_raw, 2) if math.isfinite(floor_raw) else round(stop_f, 2)
    else:
        floor = 0.0
    first = round(max(high, floor), 2)
    second = round(min(first, max(low, floor)), 2)
    low_disc = low * 0.98
    third_base = low_disc if math.isfinite(low_disc) else low
    third = round(min(second, max(third_base, floor)), 2)
    plan["tranches"] = [
        {**tranches[0], "limit_price": first},
        {**tranches[1], "limit_price": second},
        {**tranches[2], "limit_price": third},
    ]


def _apply_evidence_veto_to_plan(
    plan: dict[str, Any],
    exit_plan: dict[str, Any],
    decision: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Ensure a non-actionable decision cannot leak generic execution prices."""
    if decision not in _NON_ACTIONABLE_PRICE_DECISIONS:
        return plan, exit_plan
    return (
        {**plan, "buy_range": [], "tranches": [], "risk_stop": None},
        {
            "stop": None,
            "targets": [],
            "time_stop_days": None,
            "trailing_stop_pct": None,
            "policy": None,
        },
    )


def _query_optional_ids(
    db: Session,
    sql_template: str,
    ids: list[str] | None,
    params: dict[str, Any],
    *,
    col: str = "stock_id",
) -> list[Any]:
    if not ids:
        return db.execute(text(sql_template.format(id_filter="")), params).fetchall()
    stmt = text(sql_template.format(id_filter=f" AND {col} IN :sids ")).bindparams(
        bindparam("sids", expanding=True)
    )
    rows: list[Any] = []
    for i in range(0, len(ids), 500):
        rows.extend(db.execute(stmt, {**params, "sids": ids[i : i + 500]}).fetchall())
    return rows


def build_entry_signals(
    db: Session,
    stock_ids: list[str] | None = None,
    as_of: date | datetime | str | None = None,
    limit: int = 5000,
    strategy_decisions: dict[str, dict[str, Any]] | None = None,
    valuation_map: dict[str, dict[str, Any]] | None = None,
    use_nature_cache: bool = True,
    group_map: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Score entries with valuation, price location, chips and branch coverage.

    A missing branch history is disclosed rather than treated as a failing score,
    so a static watchlist remains useful while the scheduled backfill grows.
    """
    if as_of is not None:
        parsed_as_of = _to_date(as_of)
        if parsed_as_of is None:
            raise ValueError(f"Invalid as_of date: {as_of!r}")
        as_of = parsed_as_of
    else:
        as_of = _latest_kline_date(db) or date.today()
    requested = list(dict.fromkeys(str(x).strip() for x in (stock_ids or []) if str(x).strip()))
    if requested:
        stmt = text(
            "SELECT stock_id, name, industry FROM stock_basic WHERE stock_id IN :sids"
        ).bindparams(bindparam("sids", expanding=True))
        base_rows: list[Any] = []
        for i in range(0, len(requested), 500):
            base_rows.extend(db.execute(stmt, {"sids": requested[i : i + 500]}).fetchall())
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
        return {"as_of": as_of.isoformat(), "count": 0, "items": []}

    scoped = ids if requested else None
    as_of_iso = as_of.isoformat()
    def _minus(d: date, days: int) -> date:
        try:
            return d - timedelta(days=days)
        except OverflowError:
            return date.min

    start = _minus(as_of, 75)
    ohlc_cols = _kline_ohlc_cols(db)
    ohlc_select = (", " + ", ".join(ohlc_cols)) if ohlc_cols else ""
    ohlc_clause = _kline_ohlc_positive_clause(ohlc_cols)
    k_rows = _query_optional_ids(
        db,
        f"""
        SELECT date, stock_id, close, volume, ma20, ma20_slope_pct{ohlc_select}
        FROM kline_technical
        WHERE date >= :start AND date <= :as_of
          AND close IS NOT NULL AND typeof(close) IN ('integer', 'real') AND close > 0 AND close < 9e999
          AND volume IS NOT NULL AND typeof(volume) IN ('integer', 'real') AND volume > 0 AND volume < 9e999{ohlc_clause}
          {{id_filter}}
        ORDER BY stock_id, date
        """,
        scoped,
        {"start": start.isoformat(), "as_of": as_of_iso},
    )
    kline_map: dict[str, list[dict[str, Any]]] = defaultdict(list)
    allowed = set(ids)
    for row in k_rows:
        sid = str(row[1])
        if sid not in allowed or row[2] is None:
            continue
        close_val = _safe_finite_float(row[2])
        vol_raw = _safe_finite_float(row[3])
        if close_val is None or close_val <= 0 or vol_raw is None or vol_raw <= 0:
            continue
        ohlc_ok = True
        for idx_offset in range(len(ohlc_cols)):
            ov = _safe_finite_float(row[6 + idx_offset])
            if ov is None or ov <= 0:
                ohlc_ok = False
                break
        if not ohlc_ok:
            continue
        kline_map[sid].append(
            {
                "date": str(row[0]),
                "close": close_val,
                "volume": int(vol_raw),
                "ma20": _safe_finite_float(row[4]),
                "ma20_slope_pct": _safe_finite_float(row[5]),
            }
        )

    if group_map is not None:
        theme_map = {
            str(k): {"precise_group": str(v or ""), "hot_tags": []}
            for k, v in group_map.items()
        }
    else:
        try:
            theme_rows = _query_optional_ids(
                db,
                "SELECT stock_id, precise_group, hot_tags FROM stock_theme_cache WHERE 1=1 {id_filter}",
                scoped,
                {},
            )
            theme_map = {
                str(r[0]): {"precise_group": str(r[1] or ""), "hot_tags": _parse_tags(r[2])}
                for r in theme_rows
                if r and r[0]
            }
        except Exception:
            theme_map = {}

    if valuation_map is not None:
        resolved_valuation_map = {
            str(k): v for k, v in valuation_map.items() if isinstance(v, dict)
        }
    else:
        try:
            valuation_rows = _query_optional_ids(
                db,
                "SELECT * FROM valuation_snapshot WHERE 1=1 {id_filter}",
                scoped,
                {},
            )
            resolved_valuation_map = {
                str(r._mapping["stock_id"]): dict(r._mapping) for r in valuation_rows
            }
        except Exception:
            resolved_valuation_map = {}

    try:
        inst_rows = _query_optional_ids(
            db,
            """
            SELECT stock_id, date,
                   SUM(CASE WHEN typeof(buy) IN ('integer', 'real') AND ABS(buy) < 9e999 THEN buy ELSE 0 END)
                   - SUM(CASE WHEN typeof(sell) IN ('integer', 'real') AND ABS(sell) < 9e999 THEN sell ELSE 0 END) AS net
            FROM institutional_daily
            WHERE date > :start AND date <= :as_of {id_filter}
            GROUP BY stock_id, date
            ORDER BY stock_id, date
            """,
            scoped,
            {"start": _minus(as_of, 20).isoformat(), "as_of": as_of_iso},
        )
    except Exception:
        inst_rows = []
    # institutional_daily is stored in shares; decision payloads use board lots (last 6 trading sessions ~ 8 cal days).
    inst_daily: dict[str, list[float]] = defaultdict(list)
    for r in inst_rows:
        if r and r[0]:
            net_v = _safe_finite_float(r[2])
            if net_v is not None:
                lots_v = net_v / 1000.0
                if math.isfinite(lots_v):
                    inst_daily[str(r[0])].append(lots_v)
    institution_map: dict[str, float] = {}
    for sid, vals in inst_daily.items():
        s_val = sum(vals[-6:])
        institution_map[sid] = s_val if math.isfinite(s_val) else 0.0

    # Use each ETF's latest disclosure <= as_of (ETFs disclose on staggered dates).
    try:
        etf_rows = _query_optional_ids(
            db,
            """
            SELECT h.stock_id, COUNT(DISTINCT h.etf_id)
            FROM etf_holdings h
            JOIN (
              SELECT etf_id, MAX(date) AS max_date
              FROM etf_holdings
              WHERE date <= :as_of
              GROUP BY etf_id
            ) latest ON latest.etf_id = h.etf_id AND latest.max_date = h.date
            WHERE 1=1 {id_filter}
            GROUP BY h.stock_id
            """,
            scoped,
            {"as_of": as_of_iso},
            col="h.stock_id",
        )
    except Exception:
        etf_rows = []
    etf_map = {str(r[0]): int(r[1] or 0) for r in etf_rows}

    try:
        branch_days_rows = _query_optional_ids(
            db,
            """
            SELECT stock_id, COUNT(DISTINCT date)
            FROM daily_chip
            WHERE date >= :start AND date <= :as_of {id_filter}
            GROUP BY stock_id
            """,
            scoped,
            {"start": _minus(as_of, 90).isoformat(), "as_of": as_of_iso},
        )
    except Exception:
        branch_days_rows = []
    branch_days = {str(r[0]): int(r[1] or 0) for r in branch_days_rows}
    try:
        branch_map = {
            str(row["stock_id"]): row
            for row in key_branch_stocks(
                db,
                as_of,
                lookback=10,
                min_total_net=50,
                min_concentration=0.25,
                limit=max(len(ids), 5000) if scoped else 5000,
                stock_ids=scoped,
                use_nature_cache=use_nature_cache,
            )
        }
    except TypeError:
        raise
    except Exception:
        branch_map = {}

    out: list[dict[str, Any]] = []
    for sid in ids:
        bars = kline_map.get(sid) or []
        if len(bars) < 2:
            continue
        last = bars[-1]
        close = _safe_finite_float(last.get("close"))
        previous = _safe_finite_float(bars[-2].get("close"))
        if close is None or close <= 0.0:
            continue
        raw_day_chg = (close / previous - 1.0) * 100.0 if (previous is not None and previous > 0.0) else None
        day_chg = raw_day_chg if (raw_day_chg is not None and math.isfinite(raw_day_chg)) else None
        ma20 = _safe_finite_float(last.get("ma20"))
        if ma20 is not None and ma20 <= 0.0:
            ma20 = None
        if ma20 is None and len(bars) >= 20:
            ma20_raw = sum(float(x["close"]) / 20.0 for x in bars[-20:])
            ma20 = ma20_raw if (math.isfinite(ma20_raw) and ma20_raw > 0.0) else None
        raw_ma_gap = (close / ma20 - 1.0) * 100.0 if (ma20 is not None and ma20 > 0.0) else None
        ma_gap = raw_ma_gap if (raw_ma_gap is not None and math.isfinite(raw_ma_gap)) else None
        prev_volumes = [int(x.get("volume") or 0) for x in bars[-21:-1] if int(x.get("volume") or 0) > 0]
        avg_volume = (sum(prev_volumes) / len(prev_volumes)) if prev_volumes else None
        raw_vr = (int(last.get("volume") or 0) / avg_volume) if (avg_volume is not None and avg_volume > 0.0) else None
        volume_ratio = raw_vr if (raw_vr is not None and math.isfinite(raw_vr)) else None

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

        valuation = resolved_valuation_map.get(sid, {})
        tier = str(valuation.get("tier") or valuation.get("valuation_tier") or "未知")
        valuation_score = _VALUATION_SCORE.get(tier, 0.0)
        if tier in {"特價", "便宜"}:
            reasons.append(f"前瞻估值為{tier}")
        elif tier in {"昂貴", "瘋狂"}:
            risks.append(f"前瞻估值為{tier}")
        if valuation.get("status") not in {"ok_own_pe", "ok_peer_pe", "ok_peer_ps", "ok_own_pb", "ok_peer_pb"}:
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
        validation = (strategy_decisions or {}).get(sid)
        chase_veto = any("追價" in flag or "乖離" in flag for flag in risks)
        chase = "do_not_chase" if chase_veto else "pullback_only"
        exit_plan: dict[str, Any] = {
            "stop": plan["risk_stop"],
            "targets": [],
            "time_stop_days": None,
            "policy": None,
        }
        if validation:
            chase = str(validation.get("chase") or chase)
            validated_entry_raw = ((validation.get("entry") or {}).get("range") or [])
            validated_entry = [
                v for v in (_safe_finite_float(x) for x in validated_entry_raw) if v is not None
            ] if isinstance(validated_entry_raw, list) else []
            validated_exit = validation.get("exit") or {}
            validated_stop = _safe_finite_float(validated_exit.get("stop"))
            validated_targets_raw = validated_exit.get("targets") or []
            validated_targets = [
                v for v in (_safe_finite_float(x) for x in validated_targets_raw) if v is not None
            ] if isinstance(validated_targets_raw, list) else []
            if len(validated_entry) == 2:
                plan["buy_range"] = validated_entry
            if validated_stop is not None:
                plan["risk_stop"] = validated_stop
            if len(validated_entry) == 2 or validated_stop is not None:
                _reconcile_tranches(plan)
            exit_plan = {
                "stop": validated_stop,
                "targets": validated_targets,
                "time_stop_days": validated_exit.get("time_stop_days"),
                "trailing_stop_pct": _safe_finite_float(validated_exit.get("trailing_stop_pct")),
                "policy": validated_exit.get("policy"),
            }
            validation_decision = str(validation.get("decision") or "")
            plan, exit_plan = _apply_evidence_veto_to_plan(
                plan,
                exit_plan,
                validation_decision,
            )
            action = {
                "buy_on_confirmation": "確認後分批建倉",
                "wait_pullback": "等待回檔",
                "wait_entry_open": "等待隔日開盤確認",
                "wait_chip_confirmation": "等待籌碼確認",
                "wait_backtest_evidence": "樣本外證據不支持進場",
                "avoid_or_reduce": "避開／減碼",
                "wait_for_signal": "等待策略觸發",
            }.get(validation_decision, action)
            exit_alert_triggered = bool((validation.get("exit_alert") or {}).get("triggered"))
            if exit_alert_triggered:
                action = "避開／減碼"
                chase = "do_not_chase"
                risks.append("近 5 日分點主力與近 2 日投信同步轉賣")
                plan, exit_plan = _apply_evidence_veto_to_plan(
                    plan,
                    exit_plan,
                    "avoid_or_reduce",
                )
            if not exit_alert_triggered and validation_decision == "buy_on_confirmation":
                integrated_blockers = []
                if setup_score < 62:
                    integrated_blockers.append("綜合建倉分數尚未達 62")
                if tier in {"昂貴", "瘋狂"}:
                    integrated_blockers.append(f"估值為{tier}")
                if integrated_blockers:
                    action = "等待綜合條件確認"
                    chase = "pullback_only"
                    risks.extend(integrated_blockers)
                    plan, exit_plan = _apply_evidence_veto_to_plan(
                        plan,
                        exit_plan,
                        "wait_integrated_confirmation",
                    )
            if chase_veto:
                chase = "do_not_chase"
        out.append(
            {
                "stock_id": sid,
                "name": meta["name"],
                "industry": meta["industry"],
                "precise_group": precise_group,
                "hot_tags": tags,
                "as_of": last["date"],
                "close": close,
                "ma20": round(ma20, 2) if (ma20 is not None and math.isfinite(ma20)) else None,
                "ma20_gap_pct": round(ma_gap, 2) if (ma_gap is not None and math.isfinite(ma_gap)) else None,
                "day_chg_pct": round(day_chg, 2) if (day_chg is not None and math.isfinite(day_chg)) else None,
                "volume_ratio": round(volume_ratio, 2) if (volume_ratio is not None and math.isfinite(volume_ratio)) else None,
                "valuation_tier": tier,
                "cycle_tier": valuation.get("cycle_tier"),
                "forecast_eps": (
                    _safe_finite_float(valuation.get("forecast_eps"))
                    if _safe_finite_float(valuation.get("forecast_eps")) is not None
                    else _safe_finite_float(valuation.get("forward_eps"))
                ),
                "forecast_high_eps": _safe_finite_float(valuation.get("forecast_high_eps")),
                "forecast_confidence": valuation.get("forecast_confidence"),
                "setup_score": setup_score,
                "action": action,
                "chase": chase,
                "score_breakdown": {
                    "valuation": round(valuation_score, 1),
                    "technical": round(technical_score, 1),
                    "chips": round(chip_score, 1),
                    "branch": round(branch_score, 1),
                },
                "entry_plan": plan,
                "suggest_buy_range": plan["buy_range"],
                "suggest_stop_loss": plan["risk_stop"],
                "exit_plan": exit_plan,
                "strategy_validation": _sanitize_json_value(validation),
                "institutional_net_8d": round(inst_net, 0) if math.isfinite(inst_net) else None,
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
        "model": "valuation+price-location+chips+branch+walk-forward-v3",
        "items": out[: max(1, min(limit, 5000))],
    }


def integrate_strategy_decision(
    decision: dict[str, Any] | None,
    entry_signal: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Attach the valuation/chip/price-location verdict to a technical decision."""
    if not decision:
        return None
    merged = dict(decision)
    if not entry_signal:
        return merged
    raw_decision = str(merged.get("decision") or "")
    action = str(entry_signal.get("action") or "")
    if raw_decision == "avoid_or_reduce" or action == "避開／減碼":
        final_decision = "avoid_or_reduce"
    elif raw_decision == "wait_for_signal":
        final_decision = "wait_for_signal"
    elif raw_decision == "wait_chip_confirmation":
        final_decision = "wait_chip_confirmation"
    elif raw_decision == "wait_backtest_evidence":
        final_decision = "wait_backtest_evidence"
    elif raw_decision == "wait_entry_open":
        final_decision = "wait_entry_open"
    elif raw_decision == "buy_on_confirmation" and action == "確認後分批建倉":
        final_decision = "buy_on_confirmation"
    elif raw_decision == "wait_pullback" and action == "等待回檔":
        final_decision = "wait_pullback"
    else:
        final_decision = "wait_integrated_confirmation"
    merged["final_decision"] = final_decision
    if final_decision not in {"buy_on_confirmation", "wait_pullback"}:
        merged["entry"] = {
            **(merged.get("entry") or {}),
            "range": [],
            "valid_bars": 0,
        }
        merged["exit"] = {
            **(merged.get("exit") or {}),
            "stop": None,
            "targets": [],
            "time_stop_days": None,
            "trailing_stop_pct": None,
            "policy": None,
        }
        merged["risk_reward"] = None
    merged["integrated"] = {
        "action": action,
        "chase": entry_signal.get("chase"),
        "setup_score": entry_signal.get("setup_score"),
        "valuation_tier": entry_signal.get("valuation_tier"),
        "score_breakdown": entry_signal.get("score_breakdown") or {},
        "risk_flags": entry_signal.get("risk_flags") or [],
        "reasons": entry_signal.get("reasons") or [],
    }
    return merged
