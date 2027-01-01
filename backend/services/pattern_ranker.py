from __future__ import annotations

from datetime import date, datetime
import json
import math
import re
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.services.kline_read import aggregate_kline_bars, get_kline_series
from backend.services.pattern_catalog import (
    LOW_EDGE_REVERSAL_CANDLES,
    get_empirical_profile,
    get_empirical_scorecard,
)
from backend.services.pattern_detector import detect_all_rule
from backend.services.sql_compat import FOUR_DIGIT_STOCK_SQL, table_columns

MASTER_CACHE_TOP_N = 200
PATTERN_RANKER_VERSION = "pattern-v2-empirical-2026"
_TAIPEI_TZ = ZoneInfo("Asia/Taipei")


def _today() -> date:
    return datetime.now(_TAIPEI_TZ).date()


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
    return datetime.fromisoformat(raw[:10]).date()


def is_trading_day(d: date | None = None) -> bool:
    d = d or _today()
    return d.weekday() < 5


def ensure_pattern_rank_tables(db: Session) -> None:
    db.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS pattern_rank_cache (
              as_of TEXT NOT NULL,
              timeframe TEXT NOT NULL,
              direction TEXT NOT NULL,
              pattern_id TEXT NOT NULL,
              rank_no INTEGER NOT NULL,
              stock_id TEXT NOT NULL,
              name TEXT,
              confidence REAL,
              score REAL,
              last_anchor_date TEXT,
              close_price REAL,
              volume REAL,
              entry_price REAL,
              target_price REAL,
              stop_loss REAL,
              volume_ratio REAL,
              volume_confirmed INTEGER,
              source TEXT,
              pattern_json TEXT,
              computed_at TEXT,
              PRIMARY KEY (as_of, timeframe, direction, pattern_id, rank_no)
            )
            """
        )
    )
    db.execute(
        text(
            """
            CREATE INDEX IF NOT EXISTS idx_pattern_rank_cache_lookup
            ON pattern_rank_cache(as_of, timeframe, direction, pattern_id)
            """
        )
    )
    db.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS pattern_rank_history (
              as_of TEXT NOT NULL,
              timeframe TEXT NOT NULL,
              direction TEXT NOT NULL,
              pattern_id TEXT NOT NULL,
              rank_no INTEGER NOT NULL,
              stock_id TEXT NOT NULL,
              name TEXT,
              confidence REAL,
              score REAL,
              last_anchor_date TEXT,
              close_price REAL,
              volume REAL,
              entry_price REAL,
              target_price REAL,
              stop_loss REAL,
              volume_ratio REAL,
              volume_confirmed INTEGER,
              source TEXT,
              pattern_json TEXT,
              computed_at TEXT,
              PRIMARY KEY (as_of, timeframe, direction, pattern_id, rank_no)
            )
            """
        )
    )
    db.execute(
        text(
            """
            CREATE INDEX IF NOT EXISTS idx_pattern_rank_history_lookup
            ON pattern_rank_history(as_of, timeframe, direction, pattern_id)
            """
        )
    )
    db.execute(
        text(
            """
            CREATE INDEX IF NOT EXISTS idx_pattern_rank_history_stock
            ON pattern_rank_history(stock_id, as_of)
            """
        )
    )
    for table_name in ("pattern_rank_cache", "pattern_rank_history"):
        cols = table_columns(db, table_name)
        if "volume" not in cols:
            db.execute(text(f"ALTER TABLE {table_name} ADD COLUMN volume REAL"))
    db.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS pattern_rank_cache_meta (
              as_of TEXT PRIMARY KEY,
              min_volume REAL NOT NULL DEFAULT 0,
              top_n INTEGER NOT NULL DEFAULT 20,
              computed_at TEXT,
              version TEXT
            )
            """
        )
    )
    meta_cols = table_columns(db, "pattern_rank_cache_meta")
    if "version" not in meta_cols:
        db.execute(text("ALTER TABLE pattern_rank_cache_meta ADD COLUMN version TEXT"))
    db.commit()


def _is_bool_like(val: Any) -> bool:
    return isinstance(val, bool) or (
        type(val).__name__ == "bool" and getattr(type(val), "__module__", "") == "numpy"
    )


def _finite_float(val: Any, default: float | None = None) -> float | None:
    if val is None or _is_bool_like(val):
        return default
    try:
        out = float(val)
    except (TypeError, ValueError, OverflowError):
        return default
    return out if math.isfinite(out) else default


def _latest_kline_date(db: Session) -> date | None:
    cols = table_columns(db, "kline_technical")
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
        if not row or row[0] is None:
            continue
        raw = str(row[0]).strip()[:10]
        if len(raw) != 10 or raw[4] != "-" or raw[7] != "-":
            continue
        try:
            return date.fromisoformat(raw)
        except (TypeError, ValueError, OverflowError):
            continue
    return None


def _stock_universe(db: Session) -> list[tuple[str, str]]:
    rows = db.execute(
        text(
            f"""
            SELECT stock_id, COALESCE(name, '') AS name
            FROM stock_basic
            WHERE {FOUR_DIGIT_STOCK_SQL}
            ORDER BY stock_id
            """
        )
    ).fetchall()
    return [(str(r[0]), str(r[1] or "")) for r in rows if r and r[0]]


def _last_anchor_date(p: dict[str, Any]) -> str:
    anchors = p.get("anchors") or []
    if not anchors:
        return ""
    return str(anchors[-1].get("date") or "")


_TIER_ORDER = {"proven": 2, "conditional": 1, "low_edge": 0}


def _score_pattern(p: dict[str, Any]) -> float:
    conf = _finite_float(p.get("confidence"), 0.0) or 0.0
    confirmed = p.get("confirmed") is True
    status = str(p.get("signal_status") or ("confirmed_breakout" if confirmed else ""))
    if confirmed or status in {"confirmed_breakout", "confirmed_momentum"}:
        status_adj = 0.10
    elif status == "reference_candle":
        status_adj = -0.10
    elif status == "forming" or p.get("confirmed") is False:
        status_adj = -0.06
    else:
        status_adj = 0.0

    trend_aligned = p.get("trend_aligned")
    if trend_aligned is True:
        trend_adj = 0.08
    elif trend_aligned is False:
        trend_adj = -0.10
    else:
        trend_adj = 0.0

    vol_bonus = 0.05 if p.get("volume_confirmed") is True else 0.0
    age_val = _finite_float(p.get("age_bars"), 0.0) or 0.0
    fresh_penalty = 0.02 * min(max(age_val, 0.0), 8.0)

    tier = str(p.get("empirical_tier") or "")
    if not tier and str(p.get("pattern_id") or "") in LOW_EDGE_REVERSAL_CANDLES:
        tier = "low_edge"
    if tier == "proven":
        tier_adj = 0.06
    elif tier == "low_edge":
        tier_adj = -0.22
    else:
        tier_adj = 0.0

    src_bonus = 0.01 if p.get("source") == "rule" else 0.0
    raw = conf + status_adj + trend_adj + vol_bonus + tier_adj + src_bonus - fresh_penalty
    return round(min(1.0, max(0.0, raw)), 4)


def _close_price(bars: list[dict[str, Any]]) -> float | None:
    if not bars:
        return None
    return _finite_float(bars[-1].get("close"))


def _last_volume(bars: list[dict[str, Any]]) -> float:
    if not bars:
        return 0.0
    val = _finite_float(bars[-1].get("volume"), 0.0)
    return val if (val is not None and val >= 0.0) else 0.0


def _rank_bucket_key(p: dict[str, Any]) -> tuple[str, str]:
    direction = str(p.get("direction") or "both")
    if direction not in {"bullish", "bearish", "both"}:
        direction = "both"
    return direction, str(p.get("pattern_id") or "unknown")


def _success_rate_weight(
    pattern: dict[str, Any],
    *,
    timeframe: str | None = None,
    direction: str | None = None,
) -> float:
    emp_w = _finite_float(pattern.get("empirical_weight"))
    if emp_w is not None:
        return round(max(0.0, min(emp_w, 1.0)), 4)
    pid = str(pattern.get("pattern_id") or "").strip()
    if pid:
        emp = get_empirical_profile(
            pid,
            timeframe=timeframe or "D",
            direction=direction or pattern.get("direction"),
        )
        return round(max(0.0, min(float(emp["empirical_weight"]), 1.0)), 4)
    raw = str(pattern.get("success_rate") or "")
    m = re.search(r"(\d+(?:\.\d+)?)\s*%", raw)
    if m:
        v = _finite_float(m.group(1), 60.0) or 60.0
        return max(0.0, min(v / 100.0, 1.0))
    if "較高" in raw or "強度高" in raw:
        return 0.7
    if "中等" in raw:
        return 0.55
    if "較弱" in raw:
        return 0.5
    return 0.6


def _is_weighted_eligible(row: Any, pattern: dict[str, Any]) -> bool:
    """排除台股 9 年實測負超額的單/多根反轉 K 線與逆勢未突破醞釀型態，避免污染綜合加權排行。"""
    pid = str(pattern.get("pattern_id") or (row.get("pattern_id") if hasattr(row, "get") else "") or "").strip()
    if pid in LOW_EDGE_REVERSAL_CANDLES:
        return False
    if str(pattern.get("empirical_tier") or "") == "low_edge":
        return False
    if pattern.get("confirmed") is False and pattern.get("trend_aligned") is False:
        return False
    return True


def _weighted_signal_score(row: Any, pattern: dict[str, Any]) -> float:
    score = _finite_float(row.get("score"), 0.0) or 0.0
    confidence = _finite_float(row.get("confidence"), 0.0) or 0.0
    tf = str(row.get("timeframe") or "") or None
    direction = str(row.get("direction") or "") or None
    success = _success_rate_weight(pattern, timeframe=tf, direction=direction)
    weighted = score * 0.45 + confidence * 0.40 + success * 0.15
    return round(weighted, 4) if math.isfinite(weighted) else 0.0


def _extract_item_pattern_meta(
    pattern: dict[str, Any],
    *,
    tf: str,
    direction: str,
    pattern_id: str,
) -> dict[str, Any]:
    emp = get_empirical_profile(pattern_id, timeframe=tf, direction=direction)
    confirmed_raw = pattern.get("confirmed")
    confirmed = bool(confirmed_raw) if confirmed_raw is not None else None
    signal_status = pattern.get("signal_status")
    if not signal_status and confirmed is not None:
        if pattern_id in LOW_EDGE_REVERSAL_CANDLES:
            signal_status = "reference_candle"
        elif pattern_id in {"three_white_soldiers", "three_black_crows"}:
            signal_status = "confirmed_momentum"
        else:
            signal_status = "confirmed_breakout" if confirmed else "forming"
    trend_raw = pattern.get("trend_aligned")
    trend_aligned = bool(trend_raw) if trend_raw is not None else None
    age_raw = _finite_float(pattern.get("age_bars"))
    age_bars = int(age_raw) if age_raw is not None else None
    return {
        "confirmed": confirmed,
        "signal_status": signal_status,
        "trend_aligned": trend_aligned,
        "trend_state": pattern.get("trend_state"),
        "age_bars": age_bars,
        "empirical_tier": str(pattern.get("empirical_tier") or emp["empirical_tier"]),
    }


def _build_section_meta(tf: str, direction: str, pattern_id: str) -> dict[str, Any]:
    emp = get_empirical_profile(pattern_id, timeframe=tf, direction=direction)
    return {
        "empirical_tier": emp["empirical_tier"],
        "empirical_weight": emp["empirical_weight"],
        "taiwan_stats": emp,
    }


def _section_sort_key(section: dict[str, Any]) -> tuple[str, str, int, str]:
    tier = str(section.get("empirical_tier") or "conditional")
    return (
        str(section.get("timeframe") or ""),
        str(section.get("direction") or ""),
        -_TIER_ORDER.get(tier, 1),
        str(section.get("name_zh") or ""),
    )


def _is_valid_ohlcv_bar(bar: dict[str, Any]) -> bool:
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


def _compute_pattern_buckets(
    db: Session,
    as_of: date,
    *,
    stock_limit: int | None = None,
    min_volume: float = 0.0,
    bars_by_stock: dict[str, list[dict[str, Any]]] | None = None,
    universe: list[tuple[str, str]] | None = None,
) -> tuple[dict[tuple[str, str, str], list[dict[str, Any]]], int, int]:
    """Pure read-only point-in-time pattern bucket computation (no DDL/DML)."""
    stock_list = list(universe) if universe is not None else _stock_universe(db)
    if stock_limit:
        stock_list = stock_list[: max(1, stock_limit)]

    buckets: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    processed = 0
    skipped = 0
    as_of_iso = as_of.isoformat()

    for sid, name in stock_list:
        processed += 1
        if bars_by_stock is not None:
            raw_bars: list[dict[str, Any]] = []
            for b in bars_by_stock.get(sid) or []:
                d_iso = str(b.get("date") or "")[:10]
                if (
                    len(d_iso) != 10
                    or d_iso[4] != "-"
                    or d_iso[7] != "-"
                    or d_iso > as_of_iso
                    or not _is_valid_ohlcv_bar(b)
                ):
                    continue
                raw_bars.append({**b, "date": d_iso})
            raw_bars.sort(key=lambda b: b["date"])
            daily_all = raw_bars[-1050:]
        else:
            try:
                daily_all = get_kline_series(db, sid, limit=1050, tf="D", end=as_of)
            except Exception:
                skipped += 1
                continue
        if not daily_all or len(daily_all) < 40:
            skipped += 1
            continue
        # 日線與週線皆要求最新有效日與全市場 as_of 一致，避免停牌/下市舊股混入排行。
        if str(daily_all[-1].get("date") or "")[:10] != as_of_iso:
            continue
        daily_bars = daily_all[-240:]
        try:
            weekly_bars = aggregate_kline_bars(daily_all, "W")[-200:]
        except Exception:
            skipped += 1
            continue
        daily_volume = _last_volume(daily_bars)

        for tf, bars in (("D", daily_bars), ("W", weekly_bars)):
            if not bars or len(bars) < 40:
                skipped += 1
                continue
            volume = _last_volume(bars)
            min_vol_gate = float(min_volume or 0) * (5.0 if tf == "W" else 1.0)
            if volume < min_vol_gate:
                continue
            close = _close_price(bars)
            try:
                patterns = detect_all_rule(bars, tf=tf)
            except Exception:
                skipped += 1
                continue
            for p in patterns:
                pid = str(p.get("pattern_id") or "").strip()
                if not pid:
                    continue
                direction, pattern_id = _rank_bucket_key(p)
                item = {
                    "stock_id": sid,
                    "name": name,
                    "timeframe": tf,
                    "direction": direction,
                    "pattern_id": pattern_id,
                    "name_zh": p.get("name_zh") or pattern_id,
                    "confidence": float(p.get("confidence") or 0.0),
                    "score": _score_pattern(p),
                    "last_anchor_date": _last_anchor_date(p),
                    "close_price": close,
                    "volume": daily_volume if tf == "D" else volume,
                    "entry_price": p.get("entry_price"),
                    "target_price": p.get("target_price"),
                    "stop_loss": p.get("stop_loss"),
                    "volume_ratio": p.get("volume_ratio"),
                    "volume_confirmed": p.get("volume_confirmed"),
                    "source": p.get("source") or "rule",
                    "pattern": p,
                }
                buckets.setdefault((tf, direction, pattern_id), []).append(item)

    for items in buckets.values():
        items.sort(key=lambda x: str(x.get("stock_id") or ""))
        items.sort(
            key=lambda x: (
                x.get("score") or 0,
                x.get("confidence") or 0,
                x.get("last_anchor_date") or "",
                x.get("volume_ratio") or 0,
            ),
            reverse=True,
        )
    return buckets, processed, skipped


def rebuild_pattern_rank_cache(
    db: Session,
    *,
    as_of: date | datetime | str | None = None,
    top_n: int = 20,
    stock_limit: int | None = None,
    min_volume: float = 0.0,
) -> dict[str, Any]:
    ensure_pattern_rank_tables(db)
    as_of_d = _coerce_date(as_of) or _latest_kline_date(db)
    if as_of_d is None:
        return {"ok": False, "reason": "no_kline_data", "items_written": 0}

    as_of_iso = as_of_d.isoformat()
    buckets, processed, skipped = _compute_pattern_buckets(
        db,
        as_of_d,
        stock_limit=stock_limit,
        min_volume=min_volume,
    )

    db.execute(text("DELETE FROM pattern_rank_cache WHERE as_of=:as_of"), {"as_of": as_of_iso})
    db.execute(text("DELETE FROM pattern_rank_history WHERE as_of=:as_of"), {"as_of": as_of_iso})
    computed_at = datetime.now().isoformat(timespec="seconds")
    written = 0
    history_written = 0
    for (tf, direction, pattern_id), items in buckets.items():
        for rank_no, item in enumerate(items[:top_n], start=1):
            params = {
                "as_of": as_of_iso,
                "tf": tf,
                "direction": direction,
                "pattern_id": pattern_id,
                "rank_no": rank_no,
                "stock_id": item["stock_id"],
                "name": item["name"],
                "confidence": item["confidence"],
                "score": item["score"],
                "last_anchor_date": item["last_anchor_date"],
                "close_price": item["close_price"],
                "volume": item["volume"],
                "entry_price": item["entry_price"],
                "target_price": item["target_price"],
                "stop_loss": item["stop_loss"],
                "volume_ratio": item["volume_ratio"],
                "volume_confirmed": 1 if item["volume_confirmed"] is True else (0 if item["volume_confirmed"] is False else None),
                "source": item["source"],
                "pattern_json": json.dumps(item["pattern"], ensure_ascii=False),
                "computed_at": computed_at,
            }
            target_tables = ["pattern_rank_cache"]
            # 回測歷史只保存「標準全市場排行」，避免使用者臨時成交量篩選污染歷史樣本。
            if float(min_volume or 0) <= 0:
                target_tables.append("pattern_rank_history")
            for table_name in target_tables:
                db.execute(
                    text(
                        f"""
                        INSERT INTO {table_name}(
                          as_of, timeframe, direction, pattern_id, rank_no,
                          stock_id, name, confidence, score, last_anchor_date,
                          close_price, volume, entry_price, target_price, stop_loss,
                          volume_ratio, volume_confirmed, source, pattern_json, computed_at
                        )
                        VALUES(
                          :as_of, :tf, :direction, :pattern_id, :rank_no,
                          :stock_id, :name, :confidence, :score, :last_anchor_date,
                          :close_price, :volume, :entry_price, :target_price, :stop_loss,
                          :volume_ratio, :volume_confirmed, :source, :pattern_json, :computed_at
                        )
                        ON CONFLICT(as_of, timeframe, direction, pattern_id, rank_no) DO UPDATE SET
                          stock_id=excluded.stock_id,
                          name=excluded.name,
                          confidence=excluded.confidence,
                          score=excluded.score,
                          last_anchor_date=excluded.last_anchor_date,
                          close_price=excluded.close_price,
                          volume=excluded.volume,
                          entry_price=excluded.entry_price,
                          target_price=excluded.target_price,
                          stop_loss=excluded.stop_loss,
                          volume_ratio=excluded.volume_ratio,
                          volume_confirmed=excluded.volume_confirmed,
                          source=excluded.source,
                          pattern_json=excluded.pattern_json,
                          computed_at=excluded.computed_at
                        """
                    ),
                    params,
                )
                if table_name == "pattern_rank_history":
                    history_written += 1
            written += 1
    db.execute(
        text(
            """
            INSERT INTO pattern_rank_cache_meta(as_of, min_volume, top_n, computed_at, version)
            VALUES(:as_of, :min_volume, :top_n, :computed_at, :version)
            ON CONFLICT(as_of) DO UPDATE SET
              min_volume=excluded.min_volume,
              top_n=excluded.top_n,
              computed_at=excluded.computed_at,
              version=excluded.version
            """
        ),
        {
            "as_of": as_of_iso,
            "min_volume": float(min_volume or 0),
            "top_n": int(top_n),
            "computed_at": computed_at,
            "version": PATTERN_RANKER_VERSION,
        },
    )
    db.commit()
    return {
        "ok": True,
        "as_of": as_of_iso,
        "processed": processed,
        "skipped": skipped,
        "bucket_count": len(buckets),
        "items_written": written,
        "history_items_written": history_written,
        "min_volume": float(min_volume or 0),
        "computed_at": computed_at,
    }


def get_pattern_rank_history_dates(db: Session, limit: int = 60) -> dict[str, Any]:
    ensure_pattern_rank_tables(db)
    rows = db.execute(
        text(
            """
            SELECT as_of,
                   COUNT(*) AS item_count,
                   COUNT(DISTINCT timeframe || ':' || direction || ':' || pattern_id) AS bucket_count,
                   MAX(computed_at) AS computed_at
            FROM pattern_rank_history
            GROUP BY as_of
            ORDER BY as_of DESC
            LIMIT :limit
            """
        ),
        {"limit": max(1, min(limit, 500))},
    ).mappings().all()
    return {
        "items": [
            {
                "as_of": r["as_of"],
                "item_count": r["item_count"],
                "bucket_count": r["bucket_count"],
                "computed_at": r["computed_at"],
            }
            for r in rows
        ]
    }


def _build_weighted_rankings(rows: list[Any], top_n: int) -> list[dict[str, Any]]:
    score_map: dict[tuple[str, str], dict[str, Any]] = {}

    def ensure(tf_key: str, r: Any) -> dict[str, Any]:
        key = (tf_key, str(r["stock_id"]))
        if key not in score_map:
            score_map[key] = {
                "timeframe": tf_key,
                "stock_id": r["stock_id"],
                "name": r["name"],
                "bullish_score": 0.0,
                "bearish_score": 0.0,
                "volume": r.get("volume"),
                "bullish_count": 0,
                "bearish_count": 0,
                "patterns": [],
            }
        return score_map[key]

    for r in rows:
        direction = str(r["direction"])
        if direction not in {"bullish", "bearish"}:
            continue
        raw_pattern = r.get("pattern") if isinstance(r, dict) else None
        if isinstance(raw_pattern, dict):
            pattern = raw_pattern
        else:
            try:
                parsed = json.loads(r.get("pattern_json") or "{}")
                pattern = parsed if isinstance(parsed, dict) else {}
            except Exception:
                pattern = {}
        if not _is_weighted_eligible(r, pattern):
            continue
        tf_str = str(r["timeframe"])
        pid_str = str(r["pattern_id"])
        item_meta = _extract_item_pattern_meta(
            pattern,
            tf=tf_str,
            direction=direction,
            pattern_id=pid_str,
        )
        signal_score = _weighted_signal_score(r, pattern)
        for tf_key in (tf_str, "ALL"):
            item = ensure(tf_key, r)
            clean_vol = _finite_float(r.get("volume"))
            if tf_key == "ALL" and tf_str == "D" and clean_vol is not None:
                item["volume"] = clean_vol
            elif item.get("volume") is not None and _finite_float(item.get("volume")) is None:
                item["volume"] = None
            if direction == "bullish":
                cand = item["bullish_score"] + signal_score
                if math.isfinite(cand):
                    item["bullish_score"] = cand
                item["bullish_count"] += 1
            else:
                cand = item["bearish_score"] + signal_score
                if math.isfinite(cand):
                    item["bearish_score"] = cand
                item["bearish_count"] += 1
            item["patterns"].append(
                {
                    "timeframe": r["timeframe"],
                    "direction": direction,
                    "pattern_id": r["pattern_id"],
                    "name_zh": pattern.get("name_zh") or r["pattern_id"],
                    "rank_no": r["rank_no"],
                    "score": round(signal_score, 4),
                    "confidence": _finite_float(r.get("confidence")),
                    "fit_score": _finite_float(r.get("score")),
                    "success_weight": _success_rate_weight(pattern, timeframe=tf_str, direction=direction),
                    "confirmed": item_meta["confirmed"],
                    "signal_status": item_meta["signal_status"],
                    "trend_aligned": item_meta["trend_aligned"],
                    "empirical_tier": item_meta["empirical_tier"],
                }
            )

    sections: list[dict[str, Any]] = []
    for tf_key in ("ALL", "D", "W"):
        base_items = [v for v in score_map.values() if v["timeframe"] == tf_key]
        for direction in ("bullish", "bearish"):
            ranked = []
            for item in base_items:
                bullish = _finite_float(item["bullish_score"], 0.0) or 0.0
                bearish = _finite_float(item["bearish_score"], 0.0) or 0.0
                net = bullish - bearish if direction == "bullish" else bearish - bullish
                if not math.isfinite(net) or net <= 0:
                    continue
                pats = sorted(
                    item["patterns"],
                    key=lambda x: (
                        -float(x["score"]),
                        str(x.get("timeframe") or ""),
                        str(x.get("pattern_id") or ""),
                    ),
                )[:5]
                ranked.append(
                    {
                        "stock_id": item["stock_id"],
                        "name": item["name"],
                        "weighted_score": round(net, 4),
                        "bullish_score": round(bullish, 4),
                        "bearish_score": round(bearish, 4),
                        "volume": _finite_float(item.get("volume")),
                        "bullish_count": item["bullish_count"],
                        "bearish_count": item["bearish_count"],
                        "top_patterns": pats,
                    }
                )
            ranked.sort(key=lambda x: (-float(x["weighted_score"]), str(x.get("stock_id") or "")))
            sections.append(
                {
                    "timeframe": tf_key,
                    "direction": direction,
                    "items": ranked[:top_n],
                }
            )
    return sections


def get_pattern_rankings(
    db: Session,
    *,
    force: bool = False,
    top_n: int = 20,
    min_volume: float = 0.0,
) -> dict[str, Any]:
    ensure_pattern_rank_tables(db)
    latest = _latest_kline_date(db)
    today = _today()
    trading_day = is_trading_day(today)
    data_is_today = latest == today
    if latest is None:
        return {
            "as_of": None,
            "today": today.isoformat(),
            "is_trading_day": trading_day,
            "data_is_today": False,
            "rebuilt": False,
            "sections": [],
            "weighted_rankings": [],
            "empirical_scorecard": get_empirical_scorecard(),
        }

    count_row = db.execute(
        text("SELECT COUNT(*) FROM pattern_rank_cache WHERE as_of=:as_of"),
        {"as_of": latest.isoformat()},
    ).fetchone()
    cache_count = int(count_row[0] or 0) if count_row else 0
    meta_row = db.execute(
        text("SELECT min_volume, top_n, version FROM pattern_rank_cache_meta WHERE as_of=:as_of"),
        {"as_of": latest.isoformat()},
    ).fetchone()
    pool_n = max(int(top_n), MASTER_CACHE_TOP_N)
    meta_min_vol = _finite_float(meta_row[0]) if meta_row is not None else None
    meta_top_n = _finite_float(meta_row[1]) if meta_row is not None else None
    meta_version = str(meta_row[2] or "") if (meta_row is not None and len(meta_row) >= 3) else ""
    meta_matches = (
        meta_row is not None
        and meta_min_vol is not None
        and abs(meta_min_vol) < 0.0001
        and meta_top_n is not None
        and int(meta_top_n) >= pool_n
        and meta_version == PATTERN_RANKER_VERSION
    )
    rebuilt = False
    rebuild_result: dict[str, Any] | None = None
    # 交易日或非交易日都以最新 K 線 as_of 為基準；只要最新日尚無快取就重算。
    if force or cache_count == 0 or not meta_matches:
        # Persist one broad unfiltered master ranking. Request-specific volume
        # thresholds are applied below without replacing the cache.
        rebuild_result = rebuild_pattern_rank_cache(
            db,
            as_of=latest,
            top_n=pool_n,
            min_volume=0.0,
        )
        rebuilt = bool(rebuild_result.get("ok"))

    rows = db.execute(
        text(
            """
            SELECT *
            FROM pattern_rank_cache
            WHERE as_of=:as_of AND rank_no<=:pool_n
            ORDER BY timeframe, direction, pattern_id, rank_no
            """
        ),
        {"as_of": latest.isoformat(), "pool_n": pool_n},
    ).mappings().all()
    min_vol = _finite_float(min_volume, 0.0) or 0.0
    filtered_rows = []
    for row in rows:
        vol_val = _finite_float(row.get("volume"))
        score_val = _finite_float(row.get("score"))
        conf_val = _finite_float(row.get("confidence"))
        if score_val is None or conf_val is None:
            continue
        threshold = min_vol * 5.0 if str(row.get("timeframe")) == "W" else min_vol
        eff_vol = vol_val if vol_val is not None else 0.0
        if (vol_val is None and threshold > 0.0) or eff_vol < threshold:
            continue
        filtered_rows.append(row)

    section_map: dict[tuple[str, str, str], dict[str, Any]] = {}
    for r in filtered_rows:
        key = (str(r["timeframe"]), str(r["direction"]), str(r["pattern_id"]))
        pattern = {}
        try:
            parsed = json.loads(r.get("pattern_json") or "{}")
            pattern = parsed if isinstance(parsed, dict) else {}
        except Exception:
            pattern = {}
        if key not in section_map:
            section_map[key] = {
                "timeframe": key[0],
                "direction": key[1],
                "pattern_id": key[2],
                "name_zh": pattern.get("name_zh") or key[2],
                **_build_section_meta(key[0], key[1], key[2]),
                "items": [],
            }
        if len(section_map[key]["items"]) >= int(top_n):
            continue
        item_meta = _extract_item_pattern_meta(
            pattern,
            tf=key[0],
            direction=key[1],
            pattern_id=key[2],
        )
        section_map[key]["items"].append(
            {
                "rank_no": len(section_map[key]["items"]) + 1,
                "stock_id": r["stock_id"],
                "name": r["name"],
                "confidence": _finite_float(r.get("confidence")),
                "score": _finite_float(r.get("score")),
                "last_anchor_date": r["last_anchor_date"],
                "close_price": _finite_float(r.get("close_price")),
                "volume": _finite_float(r.get("volume")),
                "entry_price": _finite_float(r.get("entry_price")),
                "target_price": _finite_float(r.get("target_price")),
                "stop_loss": _finite_float(r.get("stop_loss")),
                "volume_ratio": _finite_float(r.get("volume_ratio")),
                "volume_confirmed": bool(r["volume_confirmed"]) if r["volume_confirmed"] is not None else None,
                "source": r["source"],
                **item_meta,
            }
        )

    sections = list(section_map.values())
    sections.sort(key=_section_sort_key)
    weighted_rankings = _build_weighted_rankings(filtered_rows, top_n)
    return {
        "as_of": latest.isoformat(),
        "today": today.isoformat(),
        "is_trading_day": trading_day,
        "data_is_today": data_is_today,
        "rebuilt": rebuilt,
        "rebuild_result": rebuild_result,
        "top_n": top_n,
        "master_top_n": pool_n,
        "min_volume": float(min_volume or 0),
        "sections": sections,
        "weighted_rankings": weighted_rankings,
        "empirical_scorecard": get_empirical_scorecard(),
    }


def compute_pattern_rankings_pit(
    db: Session,
    as_of: date | datetime | str,
    top_n: int = 200,
    min_volume: float = 0,
    *,
    stock_limit: int | None = None,
    bars_by_stock: dict[str, list[dict[str, Any]]] | None = None,
    universe: list[tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """Compute point-in-time per-pattern and weighted rankings strictly in-memory (read-only safe)."""
    as_of_d = _coerce_date(as_of) or _latest_kline_date(db)
    top_n_int = max(1, int(top_n))
    pool_n = max(top_n_int, MASTER_CACHE_TOP_N)
    min_vol = float(min_volume or 0.0)
    if as_of_d is None:
        return {
            "as_of": None,
            "top_n": top_n_int,
            "master_top_n": pool_n,
            "min_volume": min_vol,
            "processed": 0,
            "skipped": 0,
            "bucket_count": 0,
            "sections": [],
            "weighted_rankings": [],
            "stock_summary": {},
            "empirical_scorecard": get_empirical_scorecard(),
        }

    buckets, processed, skipped = _compute_pattern_buckets(
        db,
        as_of_d,
        stock_limit=stock_limit,
        min_volume=min_vol,
        bars_by_stock=bars_by_stock,
        universe=universe,
    )

    ranked_rows: list[dict[str, Any]] = []
    section_map: dict[tuple[str, str, str], dict[str, Any]] = {}
    summary_acc: dict[str, dict[str, Any]] = {}

    for key in sorted(buckets.keys()):
        tf, direction, pattern_id = key
        items = buckets[key][:pool_n]
        for rank_no, item in enumerate(items, start=1):
            vol_conf = bool(item["volume_confirmed"]) if item["volume_confirmed"] is not None else None
            pattern = item["pattern"] if isinstance(item.get("pattern"), dict) else {}
            row = {
                "timeframe": tf,
                "direction": direction,
                "pattern_id": pattern_id,
                "rank_no": rank_no,
                "stock_id": item["stock_id"],
                "name": item["name"],
                "confidence": item["confidence"],
                "score": item["score"],
                "last_anchor_date": item["last_anchor_date"],
                "close_price": item["close_price"],
                "volume": item["volume"],
                "entry_price": item["entry_price"],
                "target_price": item["target_price"],
                "stop_loss": item["stop_loss"],
                "volume_ratio": item["volume_ratio"],
                "volume_confirmed": vol_conf,
                "source": item["source"],
                "name_zh": item.get("name_zh") or pattern.get("name_zh") or pattern_id,
                "pattern": pattern,
            }
            ranked_rows.append(row)

            if key not in section_map:
                section_map[key] = {
                    "timeframe": tf,
                    "direction": direction,
                    "pattern_id": pattern_id,
                    "name_zh": pattern.get("name_zh") or pattern_id,
                    **_build_section_meta(tf, direction, pattern_id),
                    "items": [],
                }
            if len(section_map[key]["items"]) < top_n_int:
                item_meta = _extract_item_pattern_meta(
                    pattern,
                    tf=tf,
                    direction=direction,
                    pattern_id=pattern_id,
                )
                section_map[key]["items"].append(
                    {
                        "rank_no": len(section_map[key]["items"]) + 1,
                        "stock_id": row["stock_id"],
                        "name": row["name"],
                        "confidence": row["confidence"],
                        "score": row["score"],
                        "last_anchor_date": row["last_anchor_date"],
                        "close_price": row["close_price"],
                        "volume": row["volume"],
                        "entry_price": row["entry_price"],
                        "target_price": row["target_price"],
                        "stop_loss": row["stop_loss"],
                        "volume_ratio": row["volume_ratio"],
                        "volume_confirmed": vol_conf,
                        "source": row["source"],
                        **item_meta,
                    }
                )

            if direction in {"bullish", "bearish"} and _is_weighted_eligible(row, pattern):
                sid = str(row["stock_id"])
                acc = summary_acc.get(sid)
                if acc is None:
                    acc = {
                        "stock_id": sid,
                        "name": row["name"],
                        "bullish_score": 0.0,
                        "bearish_score": 0.0,
                        "bullish_count": 0,
                        "bearish_count": 0,
                        "volume": row["volume"],
                    }
                    summary_acc[sid] = acc
                if tf == "D" and row["volume"] is not None:
                    acc["volume"] = row["volume"]
                sig_score = _weighted_signal_score(row, pattern)
                if direction == "bullish":
                    acc["bullish_score"] += sig_score
                    acc["bullish_count"] += 1
                else:
                    acc["bearish_score"] += sig_score
                    acc["bearish_count"] += 1

    sections = list(section_map.values())
    sections.sort(key=_section_sort_key)
    weighted_rankings = _build_weighted_rankings(ranked_rows, top_n_int)

    stock_summary: dict[str, dict[str, Any]] = {}
    for sid, acc in summary_acc.items():
        bullish = float(acc["bullish_score"])
        bearish = float(acc["bearish_score"])
        net = bullish - bearish
        stock_summary[sid] = {
            "stock_id": sid,
            "name": acc["name"],
            "net_weighted_score": round(net, 4),
            "bullish_score": round(bullish, 4),
            "bearish_score": round(bearish, 4),
            "bullish_count": int(acc["bullish_count"]),
            "bearish_count": int(acc["bearish_count"]),
            "volume": acc["volume"],
            "direction": "bullish" if net > 0 else ("bearish" if net < 0 else "neutral"),
        }

    return {
        "as_of": as_of_d.isoformat(),
        "top_n": top_n_int,
        "master_top_n": pool_n,
        "min_volume": min_vol,
        "processed": processed,
        "skipped": skipped,
        "bucket_count": len(buckets),
        "sections": sections,
        "weighted_rankings": weighted_rankings,
        "stock_summary": stock_summary,
        "empirical_scorecard": get_empirical_scorecard(),
    }
