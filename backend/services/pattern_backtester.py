from __future__ import annotations

from datetime import date, datetime
import json
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.services.pattern_ranker import ensure_pattern_rank_tables
from backend.services.sql_compat import integer_primary_key_ddl, last_insert_id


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


def _safe_float(v: Any) -> float | None:
    try:
        if v is None:
            return None
        return float(v)
    except Exception:
        return None


def _median(vals: list[float]) -> float | None:
    if not vals:
        return None
    xs = sorted(vals)
    n = len(xs)
    mid = n // 2
    if n % 2:
        return xs[mid]
    return (xs[mid - 1] + xs[mid]) / 2


def _avg(vals: list[float]) -> float | None:
    return sum(vals) / len(vals) if vals else None


def _round(v: float | None, nd: int = 4) -> float | None:
    return round(v, nd) if v is not None else None


def _future_bars(db: Session, stock_id: str, as_of: str, hold_days: int) -> list[dict[str, Any]]:
    rows = db.execute(
        text(
            """
            SELECT date, open, high, low, close
            FROM kline_technical
            WHERE stock_id=:sid AND date>:as_of
              AND open IS NOT NULL AND high IS NOT NULL AND low IS NOT NULL AND close IS NOT NULL
              AND open > 0 AND high > 0 AND low > 0 AND close > 0
              AND volume IS NOT NULL AND volume > 0
            ORDER BY date
            LIMIT :limit
            """
        ),
        {"sid": stock_id, "as_of": as_of, "limit": max(1, hold_days)},
    ).mappings().all()
    return [dict(r) for r in rows]


def _bulk_kline_index(
    db: Session, stock_ids: list[str], min_as_of: str
) -> dict[str, tuple[list[str], list[dict[str, Any]]]]:
    if not stock_ids:
        return {}
    from sqlalchemy import bindparam

    stmt = text(
        """
        SELECT stock_id, date, open, high, low, close
        FROM kline_technical
        WHERE stock_id IN :sids AND date > :min_date
          AND open IS NOT NULL AND high IS NOT NULL AND low IS NOT NULL AND close IS NOT NULL
          AND open > 0 AND high > 0 AND low > 0 AND close > 0
          AND volume IS NOT NULL AND volume > 0
        ORDER BY stock_id, date
        """
    ).bindparams(bindparam("sids", expanding=True))
    by_stock: dict[str, tuple[list[str], list[dict[str, Any]]]] = {}
    for i in range(0, len(stock_ids), 500):
        chunk = stock_ids[i : i + 500]
        for r in db.execute(stmt, {"sids": chunk, "min_date": min_as_of}).fetchall():
            sid = str(r[0])
            d_str = str(r[1])[:10]
            dates_list, bars_list = by_stock.setdefault(sid, ([], []))
            dates_list.append(d_str)
            bars_list.append(
                {
                    "date": d_str,
                    "open": float(r[2]),
                    "high": float(r[3]),
                    "low": float(r[4]),
                    "close": float(r[5]),
                }
            )
    return by_stock


def _trade_return(direction: str, entry: float, exit_: float) -> float:
    raw = (exit_ - entry) / entry * 100.0
    if direction == "bearish":
        return -raw
    return raw


def _mfe_mae(direction: str, entry: float, bars: list[dict[str, Any]]) -> tuple[float, float]:
    if direction == "bearish":
        # 空方：最低價帶來最大有利，高價帶來最大不利
        best = max((entry - float(b["low"])) / entry * 100.0 for b in bars)
        worst = min((entry - float(b["high"])) / entry * 100.0 for b in bars)
        return best, worst
    best = max((float(b["high"]) - entry) / entry * 100.0 for b in bars)
    worst = min((float(b["low"]) - entry) / entry * 100.0 for b in bars)
    return best, worst


def _group_key(t: dict[str, Any]) -> tuple[str, str, str]:
    return (str(t["timeframe"]), str(t["direction"]), str(t["pattern_id"]))


def _summarize(trades: list[dict[str, Any]]) -> dict[str, Any]:
    returns = [float(t["return_pct"]) for t in trades if t.get("return_pct") is not None]
    mfes = [float(t["mfe_pct"]) for t in trades if t.get("mfe_pct") is not None]
    maes = [float(t["mae_pct"]) for t in trades if t.get("mae_pct") is not None]
    wins = [r for r in returns if r > 0]
    return {
        "trade_count": len(returns),
        "win_rate": (len(wins) / len(returns)) if returns else None,
        "avg_return_pct": _avg(returns),
        "median_return_pct": _median(returns),
        "avg_mfe_pct": _avg(mfes),
        "avg_mae_pct": _avg(maes),
    }


def run_pattern_rank_backtest(
    db: Session,
    *,
    start_date: date | None = None,
    end_date: date | None = None,
    hold_days: int = 5,
    min_score: float = 0.0,
    rank_limit: int = 20,
) -> dict[str, Any]:
    from bisect import bisect_right

    ensure_pattern_rank_tables(db)
    ensure_pattern_backtest_tables(db)
    hold_days = max(1, min(int(hold_days), 60))
    rank_limit = max(1, min(int(rank_limit), 50))
    min_score = max(0.0, min(float(min_score), 1.0))

    clauses = ["rank_no<=:rank_limit", "score>=:min_score"]
    params: dict[str, Any] = {"rank_limit": rank_limit, "min_score": min_score}
    if start_date is not None:
        clauses.append("as_of>=:start_date")
        params["start_date"] = start_date.isoformat()
    if end_date is not None:
        clauses.append("as_of<=:end_date")
        params["end_date"] = end_date.isoformat()

    rows = db.execute(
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

    candidate_sids = sorted({str(r["stock_id"]) for r in rows if str(r["direction"]) != "both"})
    min_as_of = min((str(r["as_of"])[:10] for r in rows), default="")
    kline_index = _bulk_kline_index(db, candidate_sids, min_as_of) if candidate_sids and min_as_of else {}

    trades: list[dict[str, Any]] = []
    pending = 0
    skipped = 0
    for r in rows:
        direction = str(r["direction"])
        if direction == "both":
            skipped += 1
            continue
        stock_id = str(r["stock_id"])
        as_of_s = str(r["as_of"])[:10]
        entry_idx = kline_index.get(stock_id)
        if not entry_idx:
            pending += 1
            continue
        dates_list, bars_list = entry_idx
        pos = bisect_right(dates_list, as_of_s)
        bars = bars_list[pos : pos + hold_days]
        if len(bars) < hold_days:
            pending += 1
            continue
        entry = _safe_float(bars[0].get("open"))
        exit_ = _safe_float(bars[-1].get("close"))
        if entry is None or exit_ is None or entry <= 0:
            skipped += 1
            continue
        ret = _trade_return(direction, entry, exit_)
        mfe, mae = _mfe_mae(direction, entry, bars)
        trades.append(
            {
                "as_of": r["as_of"],
                "timeframe": r["timeframe"],
                "direction": direction,
                "pattern_id": r["pattern_id"],
                "rank_no": r["rank_no"],
                "stock_id": stock_id,
                "name": r["name"],
                "entry_date": bars[0]["date"],
                "exit_date": bars[-1]["date"],
                "entry_price": entry,
                "exit_price": exit_,
                "return_pct": ret,
                "mfe_pct": mfe,
                "mae_pct": mae,
                "score": r["score"],
                "confidence": r["confidence"],
            }
        )

    summary = _summarize(trades)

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
                **{k: _round(v) if isinstance(v, float) else v for k, v in s.items()},
            }
        )
    group_summaries.sort(
        key=lambda x: (
            x.get("trade_count") or 0,
            -999.0 if x.get("avg_return_pct") is None else float(x["avg_return_pct"]),
        ),
        reverse=True,
    )

    created_at = datetime.now().isoformat(timespec="seconds")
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
            "start_date": start_date.isoformat() if start_date else None,
            "end_date": end_date.isoformat() if end_date else None,
            "hold_days": hold_days,
            "min_score": min_score,
            "rank_limit": rank_limit,
            "trade_count": summary["trade_count"],
            "win_rate": summary["win_rate"],
            "avg_return_pct": summary["avg_return_pct"],
            "median_return_pct": summary["median_return_pct"],
            "avg_mfe_pct": summary["avg_mfe_pct"],
            "avg_mae_pct": summary["avg_mae_pct"],
            "summary_json": json.dumps({"groups": group_summaries, "pending": pending, "skipped": skipped}, ensure_ascii=False),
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
            [{"run_id": run_id, **t} for t in trades],
        )
    db.commit()

    sample_trades = sorted(trades, key=lambda x: x["return_pct"], reverse=True)[:50]
    return {
        "run_id": run_id,
        "created_at": created_at,
        "params": {
            "start_date": start_date.isoformat() if start_date else None,
            "end_date": end_date.isoformat() if end_date else None,
            "hold_days": hold_days,
            "min_score": min_score,
            "rank_limit": rank_limit,
        },
        "source_rows": len(rows),
        "pending_no_future_data": pending,
        "skipped": skipped,
        "summary": {k: _round(v) if isinstance(v, float) else v for k, v in summary.items()},
        "groups": group_summaries[:100],
        "top_trades": [
            {**t, "return_pct": round(t["return_pct"], 4), "mfe_pct": round(t["mfe_pct"], 4), "mae_pct": round(t["mae_pct"], 4)}
            for t in sample_trades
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
    return {"items": [dict(r) for r in rows]}
