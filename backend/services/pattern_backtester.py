from __future__ import annotations

from bisect import bisect_right
from datetime import date, datetime
import json
import math
from typing import Any

from sqlalchemy import bindparam, inspect as sa_inspect, text
from sqlalchemy.orm import Session

from backend.services.pattern_ranker import (
    MASTER_CACHE_TOP_N,
    _build_weighted_rankings,
    ensure_pattern_rank_tables,
)
from backend.services.sql_compat import integer_primary_key_ddl, last_insert_id
from backend.services.strategy_lab import (
    RESEARCH_MAX_ABS_RAW_RETURN_PCT,
    RESEARCH_MAX_CONSECUTIVE_GAP_DAYS,
    ROUND_TRIP_COST_PCT,
    SLIPPAGE_BPS_PER_SIDE,
    _net_long_return,
)


def ensure_pattern_backtest_tables(db: Session) -> None:
    db.execute(
        text(
            f"""
            CREATE TABLE IF NOT EXISTS pattern_backtest_runs (
              id {integer_primary_key_ddl(db)},
              created_at TEXT NOT NULL,
              start_date TEXT,
              end_date TEXT,
              hold_days INTEGER NOT NULL,
              min_score REAL NOT NULL,
              rank_limit INTEGER NOT NULL,
              trade_count INTEGER NOT NULL,
              win_rate REAL,
              avg_return_pct REAL,
              median_return_pct REAL,
              avg_mfe_pct REAL,
              avg_mae_pct REAL,
              summary_json TEXT
            )
            """
        )
    )
    db.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS pattern_backtest_trades (
              run_id INTEGER NOT NULL,
              as_of TEXT NOT NULL,
              timeframe TEXT NOT NULL,
              direction TEXT NOT NULL,
              pattern_id TEXT NOT NULL,
              rank_no INTEGER NOT NULL,
              stock_id TEXT NOT NULL,
              name TEXT,
              entry_date TEXT,
              exit_date TEXT,
              entry_price REAL,
              exit_price REAL,
              return_pct REAL,
              mfe_pct REAL,
              mae_pct REAL,
              score REAL,
              confidence REAL,
              PRIMARY KEY (run_id, as_of, timeframe, direction, pattern_id, rank_no, stock_id)
            )
            """
        )
    )
    db.execute(
        text(
            """
            CREATE INDEX IF NOT EXISTS idx_pattern_backtest_trades_run
            ON pattern_backtest_trades(run_id)
            """
        )
    )
    db.commit()


def _coerce_date(value: date | datetime | str | None) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raw = str(value).strip()
    if not raw:
        return None
    return date.fromisoformat(raw[:10])


def _safe_float(v: Any) -> float | None:
    if v is None or isinstance(v, bool) or (type(v).__module__ == "numpy" and type(v).__name__ in ("bool", "bool_")):
        return None
    try:
        fv = float(v)
    except Exception:
        return None
    return fv if math.isfinite(fv) else None


def _median(vals: list[float]) -> float | None:
    xs = sorted(v for v in (_safe_float(x) for x in vals) if v is not None)
    if not xs:
        return None
    n = len(xs)
    mid = n // 2
    if n % 2:
        return xs[mid]
    out = xs[mid - 1] / 2.0 + xs[mid] / 2.0
    return out if math.isfinite(out) else None


def _avg(vals: list[float]) -> float | None:
    xs = [v for v in (_safe_float(x) for x in vals) if v is not None]
    if not xs:
        return None
    n = len(xs)
    out = sum(xs) / n
    if not math.isfinite(out):
        out = sum(x / n for x in xs)
    return out if math.isfinite(out) else None


def _round(v: float | None, nd: int = 4) -> float | None:
    fv = _safe_float(v)
    return round(fv, nd) if fv is not None else None


def _round_summary(summary: dict[str, Any]) -> dict[str, Any]:
    return {k: _round(v) if isinstance(v, float) else v for k, v in summary.items()}


_SQL_VALID_ISO_DATE_CLAUSE = """
              typeof(date) = 'text'
              AND date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*'
              AND (LENGTH(date) = 10 OR substr(date, 11, 1) IN (' ', 'T'))
              AND substr(date, 1, 4) >= '0001'
              AND date(substr(date, 1, 10)) = substr(date, 1, 10)
"""


def _future_bars(db: Session, stock_id: str, as_of: str, hold_days: int) -> list[dict[str, Any]]:
    as_of_iso = str(as_of)[:10]
    rows = db.execute(
        text(
            f"""
            SELECT substr(date, 1, 10) AS date, open, high, low, close
            FROM kline_technical
            WHERE stock_id=:sid AND date > :as_of_hi
              AND {_SQL_VALID_ISO_DATE_CLAUSE}
              AND open IS NOT NULL AND high IS NOT NULL AND low IS NOT NULL AND close IS NOT NULL
              AND typeof(open) IN ('integer', 'real') AND typeof(high) IN ('integer', 'real')
              AND typeof(low) IN ('integer', 'real') AND typeof(close) IN ('integer', 'real')
              AND typeof(volume) IN ('integer', 'real')
              AND open > 0 AND open < 9e999 AND high > 0 AND high < 9e999
              AND low > 0 AND low < 9e999 AND close > 0 AND close < 9e999
              AND volume IS NOT NULL AND volume > 0 AND volume < 9e999
            ORDER BY substr(date, 1, 10), date
            LIMIT :limit
            """
        ),
        {"sid": stock_id, "as_of_hi": f"{as_of_iso}~", "limit": max(1, hold_days)},
    ).mappings().all()
    return [dict(r) for r in rows]


def _bulk_kline_index(
    db: Session,
    stock_ids: list[str],
    min_as_of: str,
    *,
    include_signal_context: bool = False,
) -> dict[str, tuple[list[str], list[dict[str, Any]]]]:
    if not stock_ids:
        return {}

    min_date_iso = str(min_as_of)[:10]
    if include_signal_context:
        stmt = text(
            f"""
            WITH filtered AS (
              SELECT stock_id, date, substr(date, 1, 10) AS date_iso, open, high, low, close
              FROM kline_technical
              WHERE stock_id IN :sids
                AND {_SQL_VALID_ISO_DATE_CLAUSE}
                AND open IS NOT NULL AND high IS NOT NULL AND low IS NOT NULL AND close IS NOT NULL
                AND typeof(open) IN ('integer', 'real') AND typeof(high) IN ('integer', 'real')
                AND typeof(low) IN ('integer', 'real') AND typeof(close) IN ('integer', 'real')
                AND typeof(volume) IN ('integer', 'real')
                AND open > 0 AND open < 9e999 AND high > 0 AND high < 9e999
                AND low > 0 AND low < 9e999 AND close > 0 AND close < 9e999
                AND volume IS NOT NULL AND volume > 0 AND volume < 9e999
            ),
            prior AS (
              SELECT stock_id, date, date_iso, open, high, low, close,
                     ROW_NUMBER() OVER (PARTITION BY stock_id ORDER BY date_iso DESC, date DESC) AS rn
              FROM filtered
              WHERE date < :min_date
            )
            SELECT stock_id, date_iso, open, high, low, close, date
            FROM prior
            WHERE rn = 1
            UNION ALL
            SELECT stock_id, date_iso, open, high, low, close, date
            FROM filtered
            WHERE date >= :min_date
            ORDER BY stock_id, date_iso, date
            """
        ).bindparams(bindparam("sids", expanding=True))
        date_param = min_date_iso
    else:
        stmt = text(
            f"""
            SELECT stock_id, substr(date, 1, 10) AS date_iso, open, high, low, close, date
            FROM kline_technical
            WHERE stock_id IN :sids AND date > :min_date
              AND {_SQL_VALID_ISO_DATE_CLAUSE}
              AND open IS NOT NULL AND high IS NOT NULL AND low IS NOT NULL AND close IS NOT NULL
              AND typeof(open) IN ('integer', 'real') AND typeof(high) IN ('integer', 'real')
              AND typeof(low) IN ('integer', 'real') AND typeof(close) IN ('integer', 'real')
              AND typeof(volume) IN ('integer', 'real')
              AND open > 0 AND open < 9e999 AND high > 0 AND high < 9e999
              AND low > 0 AND low < 9e999 AND close > 0 AND close < 9e999
              AND volume IS NOT NULL AND volume > 0 AND volume < 9e999
            ORDER BY stock_id, date_iso, date
            """
        ).bindparams(bindparam("sids", expanding=True))
        date_param = f"{min_date_iso}~"
    by_stock: dict[str, tuple[list[str], list[dict[str, Any]]]] = {}
    for i in range(0, len(stock_ids), 500):
        chunk = stock_ids[i : i + 500]
        for r in db.execute(stmt, {"sids": chunk, "min_date": date_param}).fetchall():
            if not r or not r[0] or not r[1]:
                continue
            sid = str(r[0])
            d_obj = _parse_iso_date(r[1])
            if d_obj is None:
                continue
            d_str = d_obj.isoformat()
            if not include_signal_context and d_str <= min_date_iso:
                continue
            o = _safe_float(r[2])
            h = _safe_float(r[3])
            lo = _safe_float(r[4])
            c = _safe_float(r[5])
            if o is None or h is None or lo is None or c is None or o <= 0.0 or h <= 0.0 or lo <= 0.0 or c <= 0.0:
                continue
            bar = {
                "date": d_str,
                "open": o,
                "high": h,
                "low": lo,
                "close": c,
            }
            dates_list, bars_list = by_stock.setdefault(sid, ([], []))
            if dates_list and dates_list[-1] == d_str:
                bars_list[-1] = bar
            else:
                dates_list.append(d_str)
                bars_list.append(bar)
    return by_stock


def _parse_iso_date(raw: Any) -> date | None:
    if raw is None or isinstance(raw, (bytes, bytearray, bool)):
        return None
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    s = str(raw).strip()[:10]
    if len(s) != 10 or s[4] != "-" or s[7] != "-":
        return None
    if not (s[:4].isdigit() and s[5:7].isdigit() and s[8:10].isdigit()):
        return None
    try:
        return date.fromisoformat(s)
    except (TypeError, ValueError, OverflowError):
        return None


def _has_window_discontinuity(
    bars_list: list[dict[str, Any]],
    pos: int,
    hold_days: int,
    as_of_s: str,
    fallback_close: float | None,
) -> bool:
    has_signal_bar = pos >= 1 and bars_list[pos - 1]["date"] == as_of_s
    if has_signal_bar and pos >= 2:
        b_prev = bars_list[pos - 2]
        b_sig = bars_list[pos - 1]
        d_prev = _parse_iso_date(b_prev.get("date"))
        d_sig = _parse_iso_date(b_sig.get("date"))
        if d_prev is None or d_sig is None:
            return True
        if (d_sig - d_prev).days > RESEARCH_MAX_CONSECUTIVE_GAP_DAYS:
            return True
        c_prev = _safe_float(b_prev.get("close"))
        c_sig = _safe_float(b_sig.get("close"))
        if c_prev is None or c_sig is None or c_prev <= 0.0 or c_sig <= 0.0:
            return True
        raw_ret_pct = (c_sig / c_prev - 1.0) * 100.0
        if not math.isfinite(raw_ret_pct) or abs(raw_ret_pct) > RESEARCH_MAX_ABS_RAW_RETURN_PCT + 1e-9:
            return True
    if has_signal_bar:
        signal_bar: dict[str, Any] | None = bars_list[pos - 1]
    elif fallback_close is not None and math.isfinite(fallback_close) and fallback_close > 0:
        signal_bar = {"date": as_of_s, "close": float(fallback_close)}
    else:
        signal_bar = None
    window = bars_list[pos : pos + hold_days]
    chain = ([signal_bar] if signal_bar is not None else []) + window
    for b0, b1 in zip(chain, chain[1:]):
        d0 = _parse_iso_date(b0.get("date"))
        d1 = _parse_iso_date(b1.get("date"))
        if d0 is None or d1 is None:
            return True
        if (d1 - d0).days > RESEARCH_MAX_CONSECUTIVE_GAP_DAYS:
            return True
        c0 = _safe_float(b0.get("close"))
        c1 = _safe_float(b1.get("close"))
        if c0 is None or c1 is None or c0 <= 0.0 or c1 <= 0.0:
            return True
        raw_ret_pct = (c1 / c0 - 1.0) * 100.0
        if not math.isfinite(raw_ret_pct) or abs(raw_ret_pct) > RESEARCH_MAX_ABS_RAW_RETURN_PCT + 1e-9:
            return True
    return False


def _is_limit_up_locked_open(
    entry_bar: dict[str, Any],
    prev_close: float | None,
) -> bool:
    if prev_close is None or prev_close <= 0:
        return False
    prev_f = float(prev_close)
    entry_open = round(float(entry_bar["open"]), 8)
    limit_thr = prev_f * 1.095
    is_limit = (
        entry_open >= limit_thr
        if math.isfinite(limit_thr)
        else (entry_open / prev_f) >= 1.095
    )
    return is_limit and float(entry_bar["high"]) == float(entry_bar["low"])


def _evaluation_mode(direction: str, apply_costs: bool, avoidance_for_bearish: bool) -> str:
    if direction == "bearish":
        if avoidance_for_bearish:
            return "avoidance"
        return "short_net" if apply_costs else "legacy_bearish_gross"
    return "long_net" if apply_costs else "long_gross"


def _trade_return(
    direction: str,
    entry: float,
    exit_: float,
    *,
    apply_costs: bool = False,
    avoidance_for_bearish: bool = False,
) -> float:
    if not (
        isinstance(entry, (int, float))
        and isinstance(exit_, (int, float))
        and not isinstance(entry, bool)
        and not isinstance(exit_, bool)
        and math.isfinite(entry)
        and math.isfinite(exit_)
        and entry > 0.0
        and exit_ > 0.0
    ):
        return float("nan")
    if direction == "bearish":
        if avoidance_for_bearish or not apply_costs:
            raw = -((exit_ / entry - 1.0) * 100.0)
            return raw if math.isfinite(raw) else float("nan")
        slip = SLIPPAGE_BPS_PER_SIDE / 10000.0
        ratio = exit_ / entry
        if not math.isfinite(ratio):
            return float("nan")
        slip_ratio = (1.0 + slip) / (1.0 - slip)
        net = (1.0 - ratio * slip_ratio) * 100.0 - ROUND_TRIP_COST_PCT
        return net if math.isfinite(net) else float("nan")
    if apply_costs:
        return _net_long_return(entry, exit_)
    raw_long = (exit_ / entry - 1.0) * 100.0
    return raw_long if math.isfinite(raw_long) else float("nan")


def _mfe_mae(direction: str, entry: float, bars: list[dict[str, Any]]) -> tuple[float, float]:
    if direction == "bearish":
        # 空方：最低價帶來最大有利，高價帶來最大不利
        best = max((entry - float(b["low"])) / entry * 100.0 for b in bars)
        worst = min((entry - float(b["high"])) / entry * 100.0 for b in bars)
        return best, worst
    best = max((float(b["high"]) - entry) / entry * 100.0 for b in bars)
    worst = min((float(b["low"]) - entry) / entry * 100.0 for b in bars)
    return best, worst


def _parse_pattern_meta(raw_json: Any) -> tuple[bool | None, str | None, bool | None]:
    if not raw_json:
        return None, None, None
    try:
        parsed = json.loads(raw_json) if isinstance(raw_json, str) else raw_json
    except Exception:
        return None, None, None
    if not isinstance(parsed, dict):
        return None, None, None
    conf_raw = parsed.get("confirmed")
    confirmed = bool(conf_raw) if conf_raw is not None else None
    status_raw = parsed.get("signal_status")
    signal_status = str(status_raw) if status_raw else None
    trend_raw = parsed.get("trend_aligned")
    trend_aligned = bool(trend_raw) if trend_raw is not None else None
    return confirmed, signal_status, trend_aligned


def _is_confirmed_row(row: Any) -> bool:
    confirmed, signal_status, _ = _parse_pattern_meta(row.get("pattern_json") if hasattr(row, "get") else None)
    if confirmed is True:
        return True
    if signal_status in {"confirmed_breakout", "confirmed_momentum"}:
        return True
    return False


def _evaluate_target_stop_hit(
    direction: str,
    entry: float,
    target_price: float | None,
    stop_loss: float | None,
    bars: list[dict[str, Any]],
) -> str | None:
    tgt = _safe_float(target_price)
    stp = _safe_float(stop_loss)
    if tgt is None or stp is None or tgt <= 0.0 or stp <= 0.0:
        return None
    if direction == "bullish":
        if not (stp < entry < tgt):
            return None
        for b in bars:
            lo = _safe_float(b.get("low"))
            hi = _safe_float(b.get("high"))
            if lo is not None and lo <= stp:
                return "stop_first"
            if hi is not None and hi >= tgt:
                return "target_first"
        return "neither"
    if direction == "bearish":
        if not (tgt < entry < stp):
            return None
        for b in bars:
            hi = _safe_float(b.get("high"))
            lo = _safe_float(b.get("low"))
            if hi is not None and hi >= stp:
                return "stop_first"
            if lo is not None and lo <= tgt:
                return "target_first"
        return "neither"
    return None


def _market_benchmark_by_pair(
    db: Session,
    pairs: set[tuple[str, str]],
) -> dict[tuple[str, str], float]:
    """計算每個 (entry_date, exit_date) 全市場等權重 O2C 基準報酬，供計算超額報酬（Alpha）。"""
    if not pairs:
        return {}
    entry_dates = sorted({d_in for d_in, _ in pairs if d_in})
    exit_dates = sorted({d_out for _, d_out in pairs if d_out})
    if not entry_dates or not exit_dates:
        return {}

    opens_by_date: dict[str, dict[str, float]] = {}
    closes_by_date: dict[str, dict[str, float]] = {}

    open_stmt = text(
        f"""
        SELECT stock_id, substr(date, 1, 10) AS d_iso, open
        FROM kline_technical
        WHERE substr(date, 1, 10) IN :dates
          AND {_SQL_VALID_ISO_DATE_CLAUSE}
          AND open IS NOT NULL AND typeof(open) IN ('integer', 'real') AND open > 0 AND open < 9e999
          AND volume IS NOT NULL AND typeof(volume) IN ('integer', 'real') AND volume > 0 AND volume < 9e999
        """
    ).bindparams(bindparam("dates", expanding=True))
    close_stmt = text(
        f"""
        SELECT stock_id, substr(date, 1, 10) AS d_iso, close
        FROM kline_technical
        WHERE substr(date, 1, 10) IN :dates
          AND {_SQL_VALID_ISO_DATE_CLAUSE}
          AND close IS NOT NULL AND typeof(close) IN ('integer', 'real') AND close > 0 AND close < 9e999
          AND volume IS NOT NULL AND typeof(volume) IN ('integer', 'real') AND volume > 0 AND volume < 9e999
        """
    ).bindparams(bindparam("dates", expanding=True))

    try:
        for i in range(0, len(entry_dates), 200):
            chunk = entry_dates[i : i + 200]
            for r in db.execute(open_stmt, {"dates": chunk}).fetchall():
                op = _safe_float(r[2])
                if r[0] and r[1] and op is not None and op > 0.0:
                    opens_by_date.setdefault(str(r[1]), {})[str(r[0])] = op
        for i in range(0, len(exit_dates), 200):
            chunk = exit_dates[i : i + 200]
            for r in db.execute(close_stmt, {"dates": chunk}).fetchall():
                cl = _safe_float(r[2])
                if r[0] and r[1] and cl is not None and cl > 0.0:
                    closes_by_date.setdefault(str(r[1]), {})[str(r[0])] = cl
    except Exception:
        return {}

    bench: dict[tuple[str, str], float] = {}
    for d_in, d_out in pairs:
        o_map = opens_by_date.get(d_in)
        c_map = closes_by_date.get(d_out)
        if not o_map or not c_map:
            continue
        rets: list[float] = []
        for sid, op in o_map.items():
            cl = c_map.get(sid)
            if cl is None or op <= 0.0:
                continue
            r_pct = (cl / op - 1.0) * 100.0
            if math.isfinite(r_pct) and -50.0 <= r_pct <= 100.0:
                rets.append(r_pct)
        if len(rets) >= 5:
            avg_r = _avg(rets)
            if avg_r is not None:
                bench[(d_in, d_out)] = avg_r
    return bench


def _attach_market_excess(
    trades: list[dict[str, Any]],
    bench_map: dict[tuple[str, str], float],
) -> None:
    for t in trades:
        ret = _safe_float(t.get("return_pct"))
        mkt = bench_map.get((str(t.get("entry_date") or ""), str(t.get("exit_date") or "")))
        if ret is None or mkt is None:
            t["excess_return_pct"] = None
            continue
        ex = (ret + mkt) if str(t.get("direction")) == "bearish" else (ret - mkt)
        t["excess_return_pct"] = ex if math.isfinite(ex) else None


def _group_key(t: dict[str, Any]) -> tuple[str, str, str]:
    return (str(t["timeframe"]), str(t["direction"]), str(t["pattern_id"]))


def _summarize(trades: list[dict[str, Any]]) -> dict[str, Any]:
    returns = [float(t["return_pct"]) for t in trades if t.get("return_pct") is not None]
    mfes = [float(t["mfe_pct"]) for t in trades if t.get("mfe_pct") is not None]
    maes = [float(t["mae_pct"]) for t in trades if t.get("mae_pct") is not None]
    excess = [float(t["excess_return_pct"]) for t in trades if t.get("excess_return_pct") is not None]
    ts_outcomes = [str(t["target_stop_outcome"]) for t in trades if t.get("target_stop_outcome") in {"target_first", "stop_first", "neither"}]
    wins = [r for r in returns if r > 0]
    ex_wins = [e for e in excess if e > 0]
    t_hits = [o for o in ts_outcomes if o == "target_first"]
    s_hits = [o for o in ts_outcomes if o == "stop_first"]
    return {
        "trade_count": len(returns),
        "win_rate": (len(wins) / len(returns)) if returns else None,
        "avg_return_pct": _avg(returns),
        "median_return_pct": _median(returns),
        "avg_mfe_pct": _avg(mfes),
        "avg_mae_pct": _avg(maes),
        "avg_excess_return_pct": _avg(excess),
        "excess_win_rate": (len(ex_wins) / len(excess)) if excess else None,
        "target_first_rate": (len(t_hits) / len(ts_outcomes)) if ts_outcomes else None,
        "stop_first_rate": (len(s_hits) / len(ts_outcomes)) if ts_outcomes else None,
        "target_stop_evaluable_count": len(ts_outcomes),
    }


def _evaluate_candidate_trade(
    kline_index: dict[str, tuple[list[str], list[dict[str, Any]]]],
    *,
    stock_id: str,
    as_of_s: str,
    direction: str,
    hold_days: int,
    close_price_fallback: float | None,
    apply_costs: bool,
    avoidance_for_bearish: bool,
    skipped_breakdown: dict[str, int],
    target_price: float | None = None,
    stop_loss: float | None = None,
) -> tuple[str, dict[str, Any] | None]:
    entry_idx = kline_index.get(stock_id)
    if not entry_idx:
        return "pending", None
    dates_list, bars_list = entry_idx
    pos = bisect_right(dates_list, as_of_s)
    bars = bars_list[pos : pos + hold_days]
    if len(bars) < hold_days:
        return "pending", None
    entry = _safe_float(bars[0].get("open"))
    exit_ = _safe_float(bars[-1].get("close"))
    if entry is None or exit_ is None or entry <= 0.0 or round(entry, 8) <= 0.0 or exit_ <= 0.0:
        skipped_breakdown["invalid_entry"] += 1
        return "skipped", None

    prev_close: float | None = None
    if pos >= 1 and dates_list[pos - 1] == as_of_s:
        prev_close = _safe_float(bars_list[pos - 1].get("close"))
    if prev_close is None:
        prev_close = close_price_fallback

    if apply_costs:
        if _has_window_discontinuity(bars_list, pos, hold_days, as_of_s, prev_close):
            skipped_breakdown["discontinuity_quarantine"] += 1
            return "skipped", None
        if direction == "bullish" and _is_limit_up_locked_open(bars[0], prev_close):
            skipped_breakdown["limit_locked"] += 1
            return "skipped", None

    ret = _trade_return(
        direction,
        entry,
        exit_,
        apply_costs=apply_costs,
        avoidance_for_bearish=avoidance_for_bearish,
    )
    mfe, mae = _mfe_mae(direction, entry, bars)
    if not (math.isfinite(ret) and math.isfinite(mfe) and math.isfinite(mae)):
        skipped_breakdown["invalid_entry"] += 1
        return "skipped", None
    ts_outcome = _evaluate_target_stop_hit(direction, entry, target_price, stop_loss, bars)
    return (
        "ok",
        {
            "entry_date": bars[0]["date"],
            "exit_date": bars[-1]["date"],
            "entry_price": entry,
            "exit_price": exit_,
            "return_pct": ret,
            "mfe_pct": mfe,
            "mae_pct": mae,
            "target_stop_outcome": ts_outcome,
        },
    )


def _build_group_summaries(
    trades: list[dict[str, Any]],
    *,
    apply_costs: bool,
    avoidance_for_bearish: bool,
) -> list[dict[str, Any]]:
    grouped: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for t in trades:
        grouped.setdefault(_group_key(t), []).append(t)
    group_summaries = []
    for (tf, direction, pattern_id), items in grouped.items():
        s = _summarize(items)
        group_summaries.append(
            {
                "timeframe": tf,
                "direction": direction,
                "pattern_id": pattern_id,
                "evaluation_mode": _evaluation_mode(direction, apply_costs, avoidance_for_bearish),
                **_round_summary(s),
            }
        )
    group_summaries.sort(
        key=lambda x: (
            x.get("trade_count") or 0,
            -999.0 if x.get("avg_return_pct") is None else float(x["avg_return_pct"]),
        ),
        reverse=True,
    )
    return group_summaries


def run_pattern_rank_backtest(
    db: Session,
    *,
    start_date: date | None = None,
    end_date: date | None = None,
    hold_days: int = 5,
    min_score: float = 0.0,
    rank_limit: int = 20,
    apply_costs: bool = False,
    include_weighted: bool = False,
    avoidance_for_bearish: bool = False,
    confirmed_only: bool = False,
    persist: bool = True,
) -> dict[str, Any]:
    start_d = _coerce_date(start_date)
    end_d = _coerce_date(end_date)
    hold_days = max(1, min(int(hold_days), 60))
    rank_limit = max(1, min(int(rank_limit), 50))
    min_score = max(0.0, min(float(min_score), 1.0))

    if persist:
        ensure_pattern_rank_tables(db)
        ensure_pattern_backtest_tables(db)
    else:
        has_history = False
        try:
            has_history = bool(sa_inspect(db.get_bind()).has_table("pattern_rank_history"))
        except Exception:
            has_history = False
        if not has_history:
            empty_summary = _round_summary(_summarize([]))
            empty_skip = {
                "direction_both": 0,
                "limit_locked": 0,
                "discontinuity_quarantine": 0,
                "invalid_entry": 0,
            }
            return {
                "run_id": None,
                "created_at": datetime.now().isoformat(timespec="seconds"),
                "params": {
                    "start_date": start_d.isoformat() if start_d else None,
                    "end_date": end_d.isoformat() if end_d else None,
                    "hold_days": hold_days,
                    "min_score": min_score,
                    "rank_limit": rank_limit,
                    "apply_costs": bool(apply_costs),
                    "include_weighted": bool(include_weighted),
                    "avoidance_for_bearish": bool(avoidance_for_bearish),
                    "confirmed_only": bool(confirmed_only),
                },
                "source_rows": 0,
                "pending_no_future_data": 0,
                "skipped": 0,
                "skipped_breakdown": empty_skip,
                "summary": empty_summary,
                "direction_summaries": {
                    "bullish": dict(empty_summary),
                    "bearish": dict(empty_summary),
                },
                "status_summaries": {
                    "confirmed": dict(empty_summary),
                    "forming": dict(empty_summary),
                },
                "groups": [],
                "top_trades": [],
                "weighted_summary": dict(empty_summary) if include_weighted else None,
                "weighted_groups": [],
                "weighted_pending_no_future_data": 0,
                "weighted_skipped": 0,
                "weighted_skipped_breakdown": {
                    "limit_locked": 0,
                    "discontinuity_quarantine": 0,
                    "invalid_entry": 0,
                },
                "weighted_top_trades": [],
            }

    clauses = [
        "as_of IS NOT NULL",
        "typeof(as_of) = 'text'",
        "as_of GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*'",
        "rank_no<=:rank_limit",
        "score IS NOT NULL",
        "typeof(score) IN ('integer', 'real')",
        "ABS(score) < 9e999",
        "score>=:min_score",
    ]
    params: dict[str, Any] = {"rank_limit": rank_limit, "min_score": min_score}
    if start_d is not None:
        clauses.append("as_of>=:start_date")
        params["start_date"] = start_d.isoformat()
    if end_d is not None:
        clauses.append("as_of<=:end_date")
        params["end_date"] = end_d.isoformat()

    raw_rows = db.execute(
        text(
            f"""
            SELECT *
            FROM pattern_rank_history
            WHERE {' AND '.join(clauses)}
            ORDER BY as_of, timeframe, direction, pattern_id, rank_no
            """
        ),
        params,
    ).mappings().all()
    rows = [
        r
        for r in raw_rows
        if _parse_iso_date(r.get("as_of")) is not None
        and (not confirmed_only or _is_confirmed_row(r))
    ]

    weighted_candidates: list[dict[str, Any]] = []
    if include_weighted:
        pool_n = max(rank_limit, MASTER_CACHE_TOP_N)
        w_clauses = [
            "as_of IS NOT NULL",
            "typeof(as_of) = 'text'",
            "as_of GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*'",
            "rank_no<=:pool_n",
            "score IS NOT NULL",
            "typeof(score) IN ('integer', 'real')",
            "ABS(score) < 9e999",
            "score>=:min_score",
        ]
        w_params: dict[str, Any] = {"pool_n": pool_n, "min_score": min_score}
        if start_d is not None:
            w_clauses.append("as_of>=:start_date")
            w_params["start_date"] = start_d.isoformat()
        if end_d is not None:
            w_clauses.append("as_of<=:end_date")
            w_params["end_date"] = end_d.isoformat()
        weighted_source_rows = db.execute(
            text(
                f"""
                SELECT *
                FROM pattern_rank_history
                WHERE {' AND '.join(w_clauses)}
                ORDER BY as_of, timeframe, direction, pattern_id, rank_no
                """
            ),
            w_params,
        ).mappings().all()

        rows_by_date: dict[str, list[Any]] = {}
        close_fallback: dict[tuple[str, str], float | None] = {}
        for wr in weighted_source_rows:
            parsed_as_of = _parse_iso_date(wr.get("as_of"))
            if parsed_as_of is None:
                continue
            if confirmed_only and not _is_confirmed_row(wr):
                continue
            d_key = parsed_as_of.isoformat()
            rows_by_date.setdefault(d_key, []).append(wr)
            sid_key = (d_key, str(wr["stock_id"]))
            c_px = _safe_float(wr.get("close_price"))
            if c_px is not None and (sid_key not in close_fallback or str(wr["timeframe"]) == "D"):
                close_fallback[sid_key] = c_px

        for as_of_s, date_rows in rows_by_date.items():
            weighted_sections = _build_weighted_rankings(date_rows, top_n=rank_limit)
            for sec in weighted_sections:
                tf_key = str(sec["timeframe"])
                direction = str(sec["direction"])
                for rank_no, item in enumerate(sec["items"], start=1):
                    sid = str(item["stock_id"])
                    weighted_candidates.append(
                        {
                            "as_of": as_of_s,
                            "timeframe": tf_key,
                            "direction": direction,
                            "pattern_id": "weighted_composite",
                            "rank_no": rank_no,
                            "stock_id": sid,
                            "name": item.get("name") or "",
                            "score": float(item.get("weighted_score") or 0.0),
                            "confidence": None,
                            "close_price": close_fallback.get((as_of_s, sid)),
                        }
                    )

    candidate_sids = sorted(
        {str(r["stock_id"]) for r in rows if str(r["direction"]) != "both"}
        | {c["stock_id"] for c in weighted_candidates}
    )
    all_as_of = [str(r["as_of"])[:10] for r in rows] + [c["as_of"] for c in weighted_candidates]
    min_as_of = min(all_as_of, default="")
    kline_index = (
        _bulk_kline_index(db, candidate_sids, min_as_of, include_signal_context=apply_costs)
        if candidate_sids and min_as_of
        else {}
    )

    trades: list[dict[str, Any]] = []
    pending = 0
    skipped = 0
    skipped_breakdown = {
        "direction_both": 0,
        "limit_locked": 0,
        "discontinuity_quarantine": 0,
        "invalid_entry": 0,
    }
    for r in rows:
        direction = str(r["direction"])
        if direction == "both":
            skipped += 1
            skipped_breakdown["direction_both"] += 1
            continue
        stock_id = str(r["stock_id"])
        parsed_d = _parse_iso_date(r.get("as_of"))
        if parsed_d is None:
            continue
        as_of_s = parsed_d.isoformat()
        confirmed_flag, signal_status, trend_aligned = _parse_pattern_meta(r.get("pattern_json"))
        status, outcome = _evaluate_candidate_trade(
            kline_index,
            stock_id=stock_id,
            as_of_s=as_of_s,
            direction=direction,
            hold_days=hold_days,
            close_price_fallback=_safe_float(r.get("close_price")),
            apply_costs=apply_costs,
            avoidance_for_bearish=avoidance_for_bearish,
            skipped_breakdown=skipped_breakdown,
            target_price=_safe_float(r.get("target_price")),
            stop_loss=_safe_float(r.get("stop_loss")),
        )
        if status == "pending":
            pending += 1
            continue
        if status != "ok" or outcome is None:
            skipped += 1
            continue
        trades.append(
            {
                "as_of": r["as_of"],
                "timeframe": r["timeframe"],
                "direction": direction,
                "pattern_id": r["pattern_id"],
                "rank_no": r["rank_no"],
                "stock_id": stock_id,
                "name": r["name"],
                "entry_date": outcome["entry_date"],
                "exit_date": outcome["exit_date"],
                "entry_price": outcome["entry_price"],
                "exit_price": outcome["exit_price"],
                "return_pct": outcome["return_pct"],
                "mfe_pct": outcome["mfe_pct"],
                "mae_pct": outcome["mae_pct"],
                "target_stop_outcome": outcome["target_stop_outcome"],
                "confirmed": confirmed_flag,
                "signal_status": signal_status,
                "trend_aligned": trend_aligned,
                "score": _safe_float(r.get("score")),
                "confidence": _safe_float(r.get("confidence")),
                "evaluation_mode": _evaluation_mode(direction, apply_costs, avoidance_for_bearish),
            }
        )

    weighted_trades: list[dict[str, Any]] = []
    weighted_pending = 0
    weighted_skipped = 0
    weighted_skipped_breakdown = {
        "limit_locked": 0,
        "discontinuity_quarantine": 0,
        "invalid_entry": 0,
    }
    if include_weighted:
        for cand in weighted_candidates:
            status, outcome = _evaluate_candidate_trade(
                kline_index,
                stock_id=cand["stock_id"],
                as_of_s=cand["as_of"],
                direction=cand["direction"],
                hold_days=hold_days,
                close_price_fallback=cand["close_price"],
                apply_costs=apply_costs,
                avoidance_for_bearish=avoidance_for_bearish,
                skipped_breakdown=weighted_skipped_breakdown,
            )
            if status == "pending":
                weighted_pending += 1
                continue
            if status != "ok" or outcome is None:
                weighted_skipped += 1
                continue
            weighted_trades.append(
                {
                    "as_of": cand["as_of"],
                    "timeframe": cand["timeframe"],
                    "direction": cand["direction"],
                    "pattern_id": cand["pattern_id"],
                    "rank_no": cand["rank_no"],
                    "stock_id": cand["stock_id"],
                    "name": cand["name"],
                    "entry_date": outcome["entry_date"],
                    "exit_date": outcome["exit_date"],
                    "entry_price": outcome["entry_price"],
                    "exit_price": outcome["exit_price"],
                    "return_pct": outcome["return_pct"],
                    "mfe_pct": outcome["mfe_pct"],
                    "mae_pct": outcome["mae_pct"],
                    "target_stop_outcome": None,
                    "score": cand["score"],
                    "confidence": cand["confidence"],
                    "evaluation_mode": _evaluation_mode(
                        cand["direction"], apply_costs, avoidance_for_bearish
                    ),
                }
            )

    date_pairs = {
        (str(t["entry_date"]), str(t["exit_date"]))
        for t in (trades + weighted_trades)
        if t.get("entry_date") and t.get("exit_date")
    }
    bench_map = _market_benchmark_by_pair(db, date_pairs)
    _attach_market_excess(trades, bench_map)
    _attach_market_excess(weighted_trades, bench_map)

    summary = _summarize(trades)
    group_summaries = _build_group_summaries(
        trades,
        apply_costs=apply_costs,
        avoidance_for_bearish=avoidance_for_bearish,
    )
    direction_summaries = {
        d: _round_summary(_summarize([t for t in trades if t["direction"] == d]))
        for d in ("bullish", "bearish")
    }
    status_summaries = {
        "confirmed": _round_summary(
            _summarize(
                [
                    t
                    for t in trades
                    if t.get("confirmed") is True
                    or t.get("signal_status") in {"confirmed_breakout", "confirmed_momentum"}
                ]
            )
        ),
        "forming": _round_summary(
            _summarize(
                [
                    t
                    for t in trades
                    if t.get("confirmed") is False
                    and t.get("signal_status") not in {"confirmed_breakout", "confirmed_momentum"}
                ]
            )
        ),
    }
    weighted_summary = _round_summary(_summarize(weighted_trades)) if include_weighted else None
    weighted_groups = (
        _build_group_summaries(
            weighted_trades,
            apply_costs=apply_costs,
            avoidance_for_bearish=avoidance_for_bearish,
        )
        if include_weighted
        else []
    )

    created_at = datetime.now().isoformat(timespec="seconds")
    run_id: int | None = None
    if persist:
        summary_payload: dict[str, Any] = {
            "groups": group_summaries,
            "pending": pending,
            "skipped": skipped,
            "skipped_breakdown": skipped_breakdown,
            "direction_summaries": direction_summaries,
            "status_summaries": status_summaries,
            "apply_costs": bool(apply_costs),
            "include_weighted": bool(include_weighted),
            "avoidance_for_bearish": bool(avoidance_for_bearish),
            "confirmed_only": bool(confirmed_only),
        }
        if include_weighted:
            summary_payload["weighted_summary"] = weighted_summary
            summary_payload["weighted_groups"] = weighted_groups
        db.execute(
            text(
                """
                INSERT INTO pattern_backtest_runs(
                  created_at, start_date, end_date, hold_days, min_score, rank_limit,
                  trade_count, win_rate, avg_return_pct, median_return_pct,
                  avg_mfe_pct, avg_mae_pct, summary_json
                )
                VALUES(
                  :created_at, :start_date, :end_date, :hold_days, :min_score, :rank_limit,
                  :trade_count, :win_rate, :avg_return_pct, :median_return_pct,
                  :avg_mfe_pct, :avg_mae_pct, :summary_json
                )
                """
            ),
            {
                "created_at": created_at,
                "start_date": start_d.isoformat() if start_d else None,
                "end_date": end_d.isoformat() if end_d else None,
                "hold_days": hold_days,
                "min_score": min_score,
                "rank_limit": rank_limit,
                "trade_count": summary["trade_count"],
                "win_rate": summary["win_rate"],
                "avg_return_pct": summary["avg_return_pct"],
                "median_return_pct": summary["median_return_pct"],
                "avg_mfe_pct": summary["avg_mfe_pct"],
                "avg_mae_pct": summary["avg_mae_pct"],
                "summary_json": json.dumps(summary_payload, ensure_ascii=False),
            },
        )
        run_id = last_insert_id(db)

        if trades:
            db.execute(
                text(
                    """
                    INSERT INTO pattern_backtest_trades(
                      run_id, as_of, timeframe, direction, pattern_id, rank_no,
                      stock_id, name, entry_date, exit_date, entry_price, exit_price,
                      return_pct, mfe_pct, mae_pct, score, confidence
                    )
                    VALUES(
                      :run_id, :as_of, :timeframe, :direction, :pattern_id, :rank_no,
                      :stock_id, :name, :entry_date, :exit_date, :entry_price, :exit_price,
                      :return_pct, :mfe_pct, :mae_pct, :score, :confidence
                    )
                    """
                ),
                [
                    {
                        "run_id": run_id,
                        "as_of": t["as_of"],
                        "timeframe": t["timeframe"],
                        "direction": t["direction"],
                        "pattern_id": t["pattern_id"],
                        "rank_no": t["rank_no"],
                        "stock_id": t["stock_id"],
                        "name": t["name"],
                        "entry_date": t["entry_date"],
                        "exit_date": t["exit_date"],
                        "entry_price": t["entry_price"],
                        "exit_price": t["exit_price"],
                        "return_pct": t["return_pct"],
                        "mfe_pct": t["mfe_pct"],
                        "mae_pct": t["mae_pct"],
                        "score": t["score"],
                        "confidence": t["confidence"],
                    }
                    for t in trades
                ],
            )
        db.commit()

    sample_trades = sorted(trades, key=lambda x: x["return_pct"], reverse=True)[:50]
    weighted_sample_trades = sorted(weighted_trades, key=lambda x: x["return_pct"], reverse=True)[:50]
    return {
        "run_id": run_id,
        "created_at": created_at,
        "params": {
            "start_date": start_d.isoformat() if start_d else None,
            "end_date": end_d.isoformat() if end_d else None,
            "hold_days": hold_days,
            "min_score": min_score,
            "rank_limit": rank_limit,
            "apply_costs": bool(apply_costs),
            "include_weighted": bool(include_weighted),
            "avoidance_for_bearish": bool(avoidance_for_bearish),
            "confirmed_only": bool(confirmed_only),
        },
        "source_rows": len(rows),
        "pending_no_future_data": pending,
        "skipped": skipped,
        "skipped_breakdown": skipped_breakdown,
        "summary": _round_summary(summary),
        "direction_summaries": direction_summaries,
        "status_summaries": status_summaries,
        "groups": group_summaries[:100],
        "top_trades": [
            {
                **t,
                "return_pct": _round(t.get("return_pct"), 4),
                "excess_return_pct": _round(t.get("excess_return_pct"), 4),
                "mfe_pct": _round(t.get("mfe_pct"), 4),
                "mae_pct": _round(t.get("mae_pct"), 4),
            }
            for t in sample_trades
        ],
        "weighted_summary": weighted_summary,
        "weighted_groups": weighted_groups[:100],
        "weighted_pending_no_future_data": weighted_pending,
        "weighted_skipped": weighted_skipped,
        "weighted_skipped_breakdown": weighted_skipped_breakdown,
        "weighted_top_trades": [
            {
                **t,
                "return_pct": _round(t.get("return_pct"), 4),
                "excess_return_pct": _round(t.get("excess_return_pct"), 4),
                "mfe_pct": _round(t.get("mfe_pct"), 4),
                "mae_pct": _round(t.get("mae_pct"), 4),
            }
            for t in weighted_sample_trades
        ],
    }


def list_pattern_backtest_runs(db: Session, limit: int = 20) -> dict[str, Any]:
    ensure_pattern_backtest_tables(db)
    rows = db.execute(
        text(
            """
            SELECT id, created_at, start_date, end_date, hold_days, min_score, rank_limit,
                   trade_count, win_rate, avg_return_pct, median_return_pct, avg_mfe_pct, avg_mae_pct
            FROM pattern_backtest_runs
            ORDER BY id DESC
            LIMIT :limit
            """
        ),
        {"limit": max(1, min(limit, 100))},
    ).mappings().all()
    items: list[dict[str, Any]] = []
    for r in rows:
        item = dict(r)
        for key in ("min_score", "win_rate", "avg_return_pct", "median_return_pct", "avg_mfe_pct", "avg_mae_pct"):
            if key in item:
                item[key] = _safe_float(item.get(key))
        for key, val in list(item.items()):
            if isinstance(val, float) and not math.isfinite(val):
                item[key] = None
        items.append(item)
    return {"items": items}
