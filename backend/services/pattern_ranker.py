from __future__ import annotations

from datetime import date, datetime
import json
import re
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.services.kline_read import aggregate_kline_bars, get_kline_series
from backend.services.pattern_detector import detect_all_rule
from backend.services.sql_compat import FOUR_DIGIT_STOCK_SQL, table_columns

MASTER_CACHE_TOP_N = 200
_TAIPEI_TZ = ZoneInfo("Asia/Taipei")


def _today() -> date:
    return datetime.now(_TAIPEI_TZ).date()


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
              computed_at TEXT
            )
            """
        )
    )
    db.commit()


def _latest_kline_date(db: Session) -> date | None:
    row = db.execute(
        text(
            """
            SELECT MAX(date) FROM kline_technical
            WHERE open IS NOT NULL AND high IS NOT NULL AND low IS NOT NULL AND close IS NOT NULL
              AND open > 0 AND high > 0 AND low > 0 AND close > 0
              AND volume IS NOT NULL AND volume > 0
            """
        )
    ).fetchone()
    if not row or not row[0]:
        row = db.execute(text("SELECT MAX(date) FROM kline_technical")).fetchone()
    if not row or not row[0]:
        return None
    return datetime.fromisoformat(str(row[0])[:10]).date()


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


def _score_pattern(p: dict[str, Any]) -> float:
    conf = float(p.get("confidence") or 0.0)
    vol_bonus = 0.04 if p.get("volume_confirmed") is True else 0.0
    src_bonus = 0.01 if p.get("source") == "rule" else 0.0
    return round(min(1.0, conf + vol_bonus + src_bonus), 4)


def _close_price(bars: list[dict[str, Any]]) -> float | None:
    if not bars:
        return None
    try:
        return float(bars[-1]["close"])
    except Exception:
        return None


def _last_volume(bars: list[dict[str, Any]]) -> float:
    if not bars:
        return 0.0
    try:
        return float(bars[-1].get("volume") or 0)
    except Exception:
        return 0.0


def _rank_bucket_key(p: dict[str, Any]) -> tuple[str, str]:
    direction = str(p.get("direction") or "both")
    if direction not in {"bullish", "bearish", "both"}:
        direction = "both"
    return direction, str(p.get("pattern_id") or "unknown")


def _success_rate_weight(pattern: dict[str, Any]) -> float:
    raw = str(pattern.get("success_rate") or "")
    m = re.search(r"(\d+(?:\.\d+)?)\s*%", raw)
    if m:
        v = float(m.group(1))
        return max(0.0, min(v / 100.0, 1.0))
    if "較高" in raw or "強度高" in raw:
        return 0.7
    if "中等" in raw:
        return 0.55
    if "較弱" in raw:
        return 0.5
    return 0.6


def _weighted_signal_score(row: Any, pattern: dict[str, Any]) -> float:
    score = float(row.get("score") or 0.0)
    confidence = float(row.get("confidence") or 0.0)
    success = _success_rate_weight(pattern)
    return round(score * 0.45 + confidence * 0.40 + success * 0.15, 4)


def rebuild_pattern_rank_cache(
    db: Session,
    *,
    as_of: date | None = None,
    top_n: int = 20,
    stock_limit: int | None = None,
    min_volume: float = 0.0,
) -> dict[str, Any]:
    ensure_pattern_rank_tables(db)
    as_of = as_of or _latest_kline_date(db)
    if as_of is None:
        return {"ok": False, "reason": "no_kline_data", "items_written": 0}

    universe = _stock_universe(db)
    if stock_limit:
        universe = universe[: max(1, stock_limit)]

    buckets: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    processed = 0
    skipped = 0
    as_of_iso = as_of.isoformat()

    for sid, name in universe:
        processed += 1
        try:
            daily_all = get_kline_series(db, sid, limit=1050, tf="D")
        except Exception:
            skipped += 1
            continue
        if not daily_all or len(daily_all) < 40:
            skipped += 1
            continue
        # 日線與週線皆要求最新有效日與全市場 as_of 一致，避免停牌/下市舊股混入排行。
        if str(daily_all[-1].get("date")) != as_of_iso:
            continue
        daily_bars = daily_all[-240:]
        weekly_bars = aggregate_kline_bars(daily_all, "W")[-200:]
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
                patterns = detect_all_rule(bars)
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

    db.execute(text("DELETE FROM pattern_rank_cache WHERE as_of=:as_of"), {"as_of": as_of_iso})
    db.execute(text("DELETE FROM pattern_rank_history WHERE as_of=:as_of"), {"as_of": as_of_iso})
    computed_at = datetime.now().isoformat(timespec="seconds")
    written = 0
    history_written = 0
    for (tf, direction, pattern_id), items in buckets.items():
        items.sort(
            key=lambda x: (
                x.get("score") or 0,
                x.get("confidence") or 0,
                x.get("last_anchor_date") or "",
                x.get("volume_ratio") or 0,
            ),
            reverse=True,
        )
        for rank_no, item in enumerate(items[:top_n], start=1):
            params = {
                "as_of": as_of.isoformat(),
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
            INSERT INTO pattern_rank_cache_meta(as_of, min_volume, top_n, computed_at)
            VALUES(:as_of, :min_volume, :top_n, :computed_at)
            ON CONFLICT(as_of) DO UPDATE SET
              min_volume=excluded.min_volume,
              top_n=excluded.top_n,
              computed_at=excluded.computed_at
            """
        ),
        {"as_of": as_of.isoformat(), "min_volume": float(min_volume or 0), "top_n": int(top_n), "computed_at": computed_at},
    )
    db.commit()
    return {
        "ok": True,
        "as_of": as_of.isoformat(),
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
        try:
            pattern = json.loads(r.get("pattern_json") or "{}")
        except Exception:
            pattern = {}
        signal_score = _weighted_signal_score(r, pattern)
        for tf_key in (str(r["timeframe"]), "ALL"):
            item = ensure(tf_key, r)
            if tf_key == "ALL" and str(r["timeframe"]) == "D" and r.get("volume") is not None:
                item["volume"] = r.get("volume")
            if direction == "bullish":
                item["bullish_score"] += signal_score
                item["bullish_count"] += 1
            else:
                item["bearish_score"] += signal_score
                item["bearish_count"] += 1
            item["patterns"].append(
                {
                    "timeframe": r["timeframe"],
                    "direction": direction,
                    "pattern_id": r["pattern_id"],
                    "name_zh": pattern.get("name_zh") or r["pattern_id"],
                    "rank_no": r["rank_no"],
                    "score": round(signal_score, 4),
                    "confidence": r["confidence"],
                    "fit_score": r["score"],
                    "success_weight": _success_rate_weight(pattern),
                }
            )

    sections: list[dict[str, Any]] = []
    for tf_key in ("ALL", "D", "W"):
        base_items = [v for v in score_map.values() if v["timeframe"] == tf_key]
        for direction in ("bullish", "bearish"):
            ranked = []
            for item in base_items:
                bullish = float(item["bullish_score"])
                bearish = float(item["bearish_score"])
                net = bullish - bearish if direction == "bullish" else bearish - bullish
                if net <= 0:
                    continue
                pats = sorted(item["patterns"], key=lambda x: x["score"], reverse=True)[:5]
                ranked.append(
                    {
                        "stock_id": item["stock_id"],
                        "name": item["name"],
                        "weighted_score": round(net, 4),
                        "bullish_score": round(bullish, 4),
                        "bearish_score": round(bearish, 4),
                        "volume": item.get("volume"),
                        "bullish_count": item["bullish_count"],
                        "bearish_count": item["bearish_count"],
                        "top_patterns": pats,
                    }
                )
            ranked.sort(key=lambda x: x["weighted_score"], reverse=True)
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
        }

    count_row = db.execute(
        text("SELECT COUNT(*) FROM pattern_rank_cache WHERE as_of=:as_of"),
        {"as_of": latest.isoformat()},
    ).fetchone()
    cache_count = int(count_row[0] or 0) if count_row else 0
    meta_row = db.execute(
        text("SELECT min_volume, top_n FROM pattern_rank_cache_meta WHERE as_of=:as_of"),
        {"as_of": latest.isoformat()},
    ).fetchone()
    pool_n = max(int(top_n), MASTER_CACHE_TOP_N)
    meta_matches = (
        meta_row is not None
        and abs(float(meta_row[0] or 0)) < 0.0001
        and int(meta_row[1] or 0) >= pool_n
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
    min_vol = float(min_volume or 0.0)
    filtered_rows = [
        row for row in rows
        if float(row.get("volume") or 0.0) >= (min_vol * 5.0 if str(row.get("timeframe")) == "W" else min_vol)
    ]

    section_map: dict[tuple[str, str, str], dict[str, Any]] = {}
    for r in filtered_rows:
        key = (str(r["timeframe"]), str(r["direction"]), str(r["pattern_id"]))
        if key not in section_map:
            pattern = {}
            try:
                pattern = json.loads(r.get("pattern_json") or "{}")
            except Exception:
                pattern = {}
            section_map[key] = {
                "timeframe": key[0],
                "direction": key[1],
                "pattern_id": key[2],
                "name_zh": pattern.get("name_zh") or key[2],
                "items": [],
            }
        if len(section_map[key]["items"]) >= int(top_n):
            continue
        section_map[key]["items"].append(
            {
                "rank_no": len(section_map[key]["items"]) + 1,
                "stock_id": r["stock_id"],
                "name": r["name"],
                "confidence": r["confidence"],
                "score": r["score"],
                "last_anchor_date": r["last_anchor_date"],
                "close_price": r["close_price"],
                "volume": r.get("volume"),
                "entry_price": r["entry_price"],
                "target_price": r["target_price"],
                "stop_loss": r["stop_loss"],
                "volume_ratio": r["volume_ratio"],
                "volume_confirmed": bool(r["volume_confirmed"]) if r["volume_confirmed"] is not None else None,
                "source": r["source"],
            }
        )

    sections = list(section_map.values())
    sections.sort(key=lambda s: (s["timeframe"], s["direction"], s["name_zh"]))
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
    }
