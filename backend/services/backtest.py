# backend/services/backtest.py - 簡易回測：強勢買進訊號持有 N 日報酬
from __future__ import annotations

from datetime import date, datetime
import math
from typing import Any, List, Optional
from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.services.screening_engine import (
    screening_seven_factors,
    screening_high_risk,
    generate_signal,
)
from backend.services.strategy_lab import (
    BUY_COMMISSION_PCT,
    SELL_COMMISSION_PCT,
    SELL_TAX_PCT,
    SLIPPAGE_BPS_PER_SIDE,
    ROUND_TRIP_COST_PCT,
    RESEARCH_MAX_CONSECUTIVE_GAP_DAYS,
    RESEARCH_MAX_ABS_RAW_RETURN_PCT,
)

_VALID_EXECUTION_MODES = frozenset({"legacy_close", "next_open"})


def _to_date(value: date | datetime | str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _apply_tw_long_costs(entry_price: float, exit_price: float) -> float:
    if (
        not isinstance(entry_price, (int, float))
        or not isinstance(exit_price, (int, float))
        or isinstance(entry_price, bool)
        or isinstance(exit_price, bool)
        or not math.isfinite(entry_price)
        or not math.isfinite(exit_price)
        or entry_price <= 0.0
        or exit_price <= 0.0
    ):
        return float("nan")
    slippage = SLIPPAGE_BPS_PER_SIDE / 10000.0
    ratio = exit_price / entry_price
    if not math.isfinite(ratio):
        return float("nan")
    slip_factor = (1.0 - slippage) / (1.0 + slippage)
    net = (ratio * slip_factor - 1.0) * 100.0 - ROUND_TRIP_COST_PCT
    return net if math.isfinite(net) else float("nan")


def _valid_ohlcv(bar: dict[str, Any]) -> bool:
    for field in ("open", "high", "low", "close", "volume"):
        raw = bar.get(field)
        if raw is None:
            return False
        try:
            val = float(raw)
        except (TypeError, ValueError):
            return False
        if not math.isfinite(val) or val <= 0.0:
            return False
    return True


def _parse_iso_date_opt(value: Any) -> date | None:
    if value is None or isinstance(value, (bytes, bytearray, bool)):
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    s = str(value).strip()[:10]
    if len(s) != 10 or s[4] != "-" or s[7] != "-":
        return None
    if not (s[:4].isdigit() and s[5:7].isdigit() and s[8:10].isdigit()):
        return None
    try:
        return date.fromisoformat(s)
    except (TypeError, ValueError, OverflowError):
        return None


def _row_to_bar(row: Any) -> dict[str, Any] | None:
    d_val = _parse_iso_date_opt(row[0]) if row else None
    if d_val is None:
        return None
    return {
        "date": d_val,
        "open": row[1],
        "high": row[2],
        "low": row[3],
        "close": row[4],
        "volume": row[5],
    }


def backtest_strong_buy(
    db: Session,
    start_date: date,
    end_date: date,
    hold_days: int = 5,
    min_volume: int = 1000,
    execution_mode: str = "legacy_close",
    apply_costs: bool = False,
    strict_pit: Optional[bool] = None,
    skipped_out: Optional[dict[str, int]] = None,
) -> List[dict]:
    """
    回測：每個交易日若出現強勢買進（七因子>=5 且非高危險），計算持有 hold_days 日報酬。
    - execution_mode="legacy_close"（預設）：沿用舊版於訊號日收盤價進場、hold_days 後收盤價出場。
    - execution_mode="next_open"：於隔日（t+1）開盤價進場、t+hold_days 收盤價出場，
      過濾漲停鎖死與資料斷層（>14 日曆日或單日原始報酬 >35%）。
    - apply_costs=True：扣除台股雙邊手續費、證交稅與雙邊滑價（與 strategy_lab.py 一致）。
    """
    if execution_mode not in _VALID_EXECUTION_MODES:
        raise ValueError(f"Unsupported execution_mode: {execution_mode!r}")
    if int(hold_days) < 1:
        raise ValueError(f"hold_days must be >= 1, got {hold_days!r}")
    hold_n = int(hold_days)
    effective_strict_pit = (execution_mode == "next_open") if strict_pit is None else bool(strict_pit)
    skipped = {
        "limit_locked": 0,
        "discontinuity_quarantine": 0,
        "invalid_entry": 0,
        "insufficient_future": 0,
    }

    try:
        try:
            kline_cols = {
                str(r[1]).lower()
                for r in db.execute(text("PRAGMA table_info(kline_technical)")).fetchall()
                if r and len(r) > 1 and r[1]
            }
        except Exception:
            kline_cols = set()
        ohlc_checks = [
            "date IS NOT NULL",
            "typeof(date) = 'text'",
            "date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*'",
            "date >= :sd AND date <= :ed",
            "close IS NOT NULL AND typeof(close) IN ('integer', 'real') AND close > 0 AND close < 9e999",
            "volume IS NOT NULL AND typeof(volume) IN ('integer', 'real') AND volume > 0 AND volume < 9e999",
        ]
        for col in ("open", "high", "low"):
            if col in kline_cols:
                ohlc_checks.append(
                    f"{col} IS NOT NULL AND typeof({col}) IN ('integer', 'real') AND {col} > 0 AND {col} < 9e999"
                )
        rows = db.execute(
            text(
                f"""
                SELECT DISTINCT date FROM kline_technical
                WHERE {' AND '.join(ohlc_checks)}
                ORDER BY date
                """
            ),
            {"sd": _to_date(start_date).isoformat(), "ed": _to_date(end_date).isoformat()},
        ).fetchall()
        if not rows:
            return []
        trading_dates: list[date] = []
        for r in rows:
            if not r or r[0] is None or isinstance(r[0], (bytes, bytearray)):
                continue
            try:
                trading_dates.append(_to_date(r[0]))
            except (TypeError, ValueError, OverflowError):
                continue
        if not trading_dates:
            return []
        results: List[dict] = []
        for i, d in enumerate(trading_dates):
            if i + hold_n >= len(trading_dates):
                break
            if effective_strict_pit:
                seven = screening_seven_factors(db, d, min_volume=min_volume, strict_recency=True)
                high_risk_ids = {
                    x["stock_id"]
                    for x in screening_high_risk(
                        db,
                        d,
                        min_volume=min_volume,
                        strict_recency=True,
                        strict_pit=True,
                    )
                }
            else:
                seven = screening_seven_factors(db, d, min_volume=min_volume)
                high_risk_ids = {x["stock_id"] for x in screening_high_risk(db, d, min_volume=min_volume)}

            sell_date = trading_dates[i + hold_n]
            sell_date_iso = sell_date.isoformat()
            d_iso = d.isoformat()

            for item in seven:
                if item.get("count_bull", 0) < 5 or item["stock_id"] in high_risk_ids:
                    continue
                sid = str(item["stock_id"])
                if effective_strict_pit:
                    sig = generate_signal(
                        db,
                        sid,
                        d,
                        seven_result=item,
                        high_risk_result=None,
                        strict_recency=True,
                    )
                else:
                    sig = generate_signal(db, sid, d, seven_result=item, high_risk_result=None)
                if sig.get("signal_type") != "strong_buy":
                    continue

                if execution_mode == "legacy_close":
                    buy_price = sig.get("close")
                    try:
                        buy_px = float(buy_price) if buy_price is not None and not isinstance(buy_price, bool) else math.nan
                    except (TypeError, ValueError):
                        buy_px = math.nan
                    if not math.isfinite(buy_px) or buy_px <= 0.0 or round(buy_px, 8) <= 0.0:
                        skipped["invalid_entry"] += 1
                        continue
                    sell_row = db.execute(
                        text("""
                            SELECT close, volume FROM kline_technical
                            WHERE stock_id = :sid AND date = :d
                              AND close IS NOT NULL AND close > 0
                              AND volume IS NOT NULL AND volume > 0
                        """),
                        {"sid": sid, "d": sell_date_iso},
                    ).fetchone()
                    sell_px = math.nan
                    sell_vol = math.nan
                    if sell_row and sell_row[0] is not None:
                        try:
                            sell_px = float(sell_row[0])
                        except (TypeError, ValueError):
                            sell_px = math.nan
                        try:
                            sell_vol = float(sell_row[1]) if len(sell_row) > 1 and sell_row[1] is not None else math.nan
                        except (TypeError, ValueError):
                            sell_vol = math.nan
                    if not (math.isfinite(sell_px) and sell_px > 0.0 and math.isfinite(sell_vol) and sell_vol > 0.0):
                        skipped["insufficient_future"] += 1
                        continue
                    gross_ret_pct = (sell_px - buy_px) / buy_px * 100.0
                    ret_pct = _apply_tw_long_costs(buy_px, sell_px) if apply_costs else gross_ret_pct
                    if not (math.isfinite(gross_ret_pct) and math.isfinite(ret_pct)):
                        skipped["invalid_entry"] += 1
                        continue
                    record: dict[str, Any] = {
                        "stock_id": sid,
                        "name": item.get("name", ""),
                        "buy_date": d_iso,
                        "sell_date": sell_date_iso,
                        "buy_price": round(buy_px, 2),
                        "sell_price": round(sell_px, 2),
                        "return_pct": round(ret_pct, 2),
                    }
                    if apply_costs:
                        record["signal_date"] = d_iso
                        record["gross_return_pct"] = round(gross_ret_pct, 2)
                        record["execution_mode"] = execution_mode
                        record["cost_applied"] = True
                    results.append(record)
                    continue

                # execution_mode == "next_open"
                entry_date = trading_dates[i + 1]
                window_rows = db.execute(
                    text("""
                        SELECT date, open, high, low, close, volume
                        FROM kline_technical
                        WHERE stock_id = :sid
                          AND date IS NOT NULL
                          AND typeof(date) = 'text'
                          AND date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*'
                          AND date >= :d AND date <= :sell_d
                        ORDER BY date
                    """),
                    {"sid": sid, "d": d_iso, "sell_d": sell_date_iso},
                ).fetchall()
                window_bars = [
                    bar
                    for r in window_rows
                    if r and r[0] is not None
                    for bar in (_row_to_bar(r),)
                    if bar is not None
                ]
                bars_by_date = {b["date"]: b for b in window_bars}
                signal_bar = bars_by_date.get(d)
                entry_bar = bars_by_date.get(entry_date)
                if (
                    signal_bar is None
                    or entry_bar is None
                    or not _valid_ohlcv(signal_bar)
                    or not _valid_ohlcv(entry_bar)
                ):
                    skipped["invalid_entry"] += 1
                    continue
                exit_bar = bars_by_date.get(sell_date)
                if exit_bar is None or not _valid_ohlcv(exit_bar):
                    skipped["insufficient_future"] += 1
                    continue

                if any(not _valid_ohlcv(b) for b in window_bars):
                    skipped["discontinuity_quarantine"] += 1
                    continue

                prev_checks = [
                    "stock_id = :sid",
                    "date IS NOT NULL",
                    "typeof(date) = 'text'",
                    "date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*'",
                    "date < :d",
                    "close IS NOT NULL AND close > 0",
                    "volume IS NOT NULL AND volume > 0",
                ]
                if {"open", "high", "low"}.issubset(kline_cols):
                    prev_checks.append(
                        "NOT ("
                        "open IS NULL AND high IS NULL AND low IS NULL "
                        "AND typeof(close) IN ('integer', 'real') AND close > 0 AND close < 9e999 "
                        "AND typeof(volume) IN ('integer', 'real') AND volume > 0 AND volume < 9e999"
                        ")"
                    )
                prev_rows = db.execute(
                    text(
                        f"""
                        SELECT date, open, high, low, close, volume
                        FROM kline_technical
                        WHERE {' AND '.join(prev_checks)}
                        ORDER BY date DESC
                        """
                    ),
                    {"sid": sid, "d": d_iso},
                ).fetchall()
                prev_bar = None
                for pr in prev_rows:
                    cand_prev = _row_to_bar(pr)
                    if cand_prev is not None:
                        prev_bar = cand_prev
                        break
                if prev_bar is not None and not _valid_ohlcv(prev_bar):
                    skipped["discontinuity_quarantine"] += 1
                    continue
                chain = ([prev_bar] if prev_bar is not None else []) + window_bars
                has_discontinuity = False
                for b_prev, b_cur in zip(chain, chain[1:]):
                    gap_days = (b_cur["date"] - b_prev["date"]).days
                    prev_c = float(b_prev["close"])
                    cur_c = float(b_cur["close"])
                    if not (math.isfinite(prev_c) and math.isfinite(cur_c) and prev_c > 0.0 and cur_c > 0.0):
                        has_discontinuity = True
                        break
                    raw_ret_pct = (cur_c / prev_c - 1.0) * 100.0
                    if (
                        not math.isfinite(raw_ret_pct)
                        or gap_days > RESEARCH_MAX_CONSECUTIVE_GAP_DAYS
                        or abs(raw_ret_pct) > RESEARCH_MAX_ABS_RAW_RETURN_PCT + 1e-9
                    ):
                        has_discontinuity = True
                        break
                if has_discontinuity:
                    skipped["discontinuity_quarantine"] += 1
                    continue

                entry_open = round(float(entry_bar["open"]), 8)
                if not math.isfinite(entry_open) or entry_open <= 0.0:
                    skipped["invalid_entry"] += 1
                    continue
                signal_close = float(signal_bar["close"])
                limit_thr = signal_close * 1.095
                is_limit_up = (
                    entry_open >= limit_thr
                    if math.isfinite(limit_thr)
                    else (entry_open / signal_close) >= 1.095
                )
                if is_limit_up and float(entry_bar["high"]) == float(entry_bar["low"]):
                    skipped["limit_locked"] += 1
                    continue

                sell_close = float(exit_bar["close"])
                gross_ret_pct = (sell_close / entry_open - 1.0) * 100.0
                ret_pct = _apply_tw_long_costs(entry_open, sell_close) if apply_costs else gross_ret_pct
                if not (math.isfinite(gross_ret_pct) and math.isfinite(ret_pct)):
                    skipped["invalid_entry"] += 1
                    continue
                results.append(
                    {
                        "stock_id": sid,
                        "name": item.get("name", ""),
                        "signal_date": d_iso,
                        "buy_date": entry_date.isoformat(),
                        "sell_date": sell_date_iso,
                        "buy_price": round(entry_open, 2),
                        "sell_price": round(sell_close, 2),
                        "gross_return_pct": round(gross_ret_pct, 2),
                        "return_pct": round(ret_pct, 2),
                        "execution_mode": execution_mode,
                        "cost_applied": bool(apply_costs),
                    }
                )
        return results
    finally:
        if skipped_out is not None:
            skipped_out.update(skipped)


def backtest_strong_buy_detailed(
    db: Session,
    start_date: date,
    end_date: date,
    hold_days: int = 5,
    min_volume: int = 1000,
    execution_mode: str = "next_open",
    apply_costs: bool = True,
    strict_pit: Optional[bool] = None,
) -> dict[str, Any]:
    """Return structured strong-buy backtest trades together with skip diagnostics and cost settings."""
    skipped: dict[str, int] = {}
    trades = backtest_strong_buy(
        db,
        start_date,
        end_date,
        hold_days=hold_days,
        min_volume=min_volume,
        execution_mode=execution_mode,
        apply_costs=apply_costs,
        strict_pit=strict_pit,
        skipped_out=skipped,
    )
    return {
        "execution_mode": execution_mode,
        "apply_costs": bool(apply_costs),
        "buy_commission_pct": BUY_COMMISSION_PCT,
        "sell_commission_pct": SELL_COMMISSION_PCT,
        "sell_tax_pct": SELL_TAX_PCT,
        "round_trip_cost_pct": ROUND_TRIP_COST_PCT,
        "slippage_bps_per_side": SLIPPAGE_BPS_PER_SIDE,
        "skipped": skipped,
        "trades": trades,
    }
