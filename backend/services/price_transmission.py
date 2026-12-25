from __future__ import annotations

import json
import hashlib
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import quote_plus

import requests
from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.services.bulk_write import upsert_many
from backend.services.industry_taxonomy import (
    get_stock_segments,
    load_industry_chain,
    relation_paths_to,
    segment_capital_flows,
    segment_membership_is_display_only,
    segment_by_id,
)


_HEADERS = {"User-Agent": "Mozilla/5.0 stock-analysis-data-loader"}
_NEWS_KEYWORDS = (
    "漲價", "缺貨", "交期", "供不應求", "調漲", "降價", "跌價",
    "擴產", "增產", "去庫存", "庫存調整", "需求成長", "需求下滑",
)

_SEGMENT_METRICS_UPSERT = """
INSERT INTO segment_metrics(
  segment_id, date, revenue_yoy_median, revenue_yoy_accel, tw_momentum_20d,
  leader_trend_summary, updated_at
)
VALUES(
  :segment_id, :date, :revenue_yoy_median, :revenue_yoy_accel, :tw_momentum_20d,
  :leader_trend_summary, :updated_at
)
ON CONFLICT(segment_id, date) DO UPDATE SET
  revenue_yoy_median=excluded.revenue_yoy_median,
  revenue_yoy_accel=excluded.revenue_yoy_accel,
  tw_momentum_20d=excluded.tw_momentum_20d,
  leader_trend_summary=excluded.leader_trend_summary,
  updated_at=excluded.updated_at
"""

_SEGMENT_NEWS_UPSERT = """
INSERT INTO segment_news_signal(
  segment_id, date, hit_count, headlines_json, updated_at
)
VALUES(
  :segment_id, :date, :hit_count, :headlines_json, :updated_at
)
ON CONFLICT(segment_id, date) DO UPDATE SET
  hit_count=excluded.hit_count,
  headlines_json=excluded.headlines_json,
  updated_at=excluded.updated_at
"""

_INDUSTRY_EVENT_UPSERT = """
INSERT INTO industry_event(
  event_id, segment_id, event_type, direction, title, source_name, source_url,
  published_at, effective_date, confidence, magnitude_text, updated_at
)
VALUES(
  :event_id, :segment_id, :event_type, :direction, :title, :source_name, :source_url,
  :published_at, :effective_date, :confidence, :magnitude_text, :updated_at
)
ON CONFLICT(event_id) DO UPDATE SET
  title=excluded.title, source_name=excluded.source_name, source_url=excluded.source_url,
  published_at=excluded.published_at, effective_date=excluded.effective_date,
  confidence=excluded.confidence, magnitude_text=excluded.magnitude_text,
  updated_at=excluded.updated_at
"""

_SEGMENT_SIGNAL_UPSERT = """
INSERT INTO segment_signal_snapshot(
  segment_id, date, direction, score, confidence, signal_types_json,
  drivers_json, updated_at
)
VALUES(
  :segment_id, :date, :direction, :score, :confidence, :signal_types_json,
  :drivers_json, :updated_at
)
ON CONFLICT(segment_id, date) DO UPDATE SET
  direction=excluded.direction, score=excluded.score, confidence=excluded.confidence,
  signal_types_json=excluded.signal_types_json, drivers_json=excluded.drivers_json,
  updated_at=excluded.updated_at
"""


def ensure_transmission_tables(db: Session) -> None:
    db.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS segment_metrics (
              segment_id TEXT NOT NULL,
              date TEXT NOT NULL,
              revenue_yoy_median REAL,
              revenue_yoy_accel REAL,
              tw_momentum_20d REAL,
              leader_trend_summary TEXT,
              updated_at TEXT,
              PRIMARY KEY (segment_id, date)
            )
            """
        )
    )
    db.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS segment_signal_snapshot (
              segment_id TEXT NOT NULL,
              date TEXT NOT NULL,
              direction TEXT NOT NULL,
              score REAL NOT NULL DEFAULT 0,
              confidence REAL NOT NULL DEFAULT 0,
              signal_types_json TEXT,
              drivers_json TEXT,
              updated_at TEXT,
              PRIMARY KEY (segment_id, date)
            )
            """
        )
    )
    db.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS segment_news_signal (
              segment_id TEXT NOT NULL,
              date TEXT NOT NULL,
              hit_count INTEGER DEFAULT 0,
              headlines_json TEXT,
              updated_at TEXT,
              PRIMARY KEY (segment_id, date)
            )
            """
        )
    )
    db.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS industry_event (
              event_id TEXT PRIMARY KEY,
              segment_id TEXT NOT NULL,
              event_type TEXT NOT NULL,
              direction TEXT NOT NULL,
              title TEXT NOT NULL,
              source_name TEXT,
              source_url TEXT,
              published_at TEXT,
              effective_date TEXT,
              confidence REAL NOT NULL DEFAULT 0,
              magnitude_text TEXT,
              updated_at TEXT
            )
            """
        )
    )


def _event_kind(title: str) -> tuple[str, str]:
    value = str(title or "")
    if "漲價" in value or "調漲" in value:
        return "price_increase", "up"
    if "降價" in value or "跌價" in value:
        return "price_decrease", "down"
    if "缺貨" in value or "供不應求" in value or "交期" in value:
        return "shortage", "up"
    if "擴產" in value or "增產" in value:
        return "capacity_expansion", "down"
    if "去庫存" in value or "庫存調整" in value:
        return "inventory_adjustment", "down"
    return "demand_signal", "up"


def _iso_published(value: str) -> str:
    try:
        return parsedate_to_datetime(str(value or "")).astimezone(timezone.utc).isoformat(timespec="seconds")
    except Exception:
        return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _segment_stock_ids(db: Session, segment_id: str) -> list[str]:
    rows = db.execute(
        text(
            """
            SELECT stock_id FROM stock_segment_map
            WHERE segment_id=:sid AND source='curated' AND confidence >= 0.8
              AND review_status LIKE 'verified%'
              AND COALESCE(sources_json, '[]') NOT IN ('', '[]')
            """
        ),
        {"sid": segment_id},
    ).fetchall()
    return [str(r[0]) for r in rows if r and r[0]]


def _revenue_yoy_stats(db: Session, stock_ids: list[str]) -> tuple[float | None, float | None]:
    if not stock_ids:
        return None, None
    placeholders = ",".join(f":s{i}" for i in range(len(stock_ids)))
    params = {f"s{i}": sid for i, sid in enumerate(stock_ids)}
    rows = db.execute(
        text(
            f"""
            SELECT stock_id, date, yoy_pct
            FROM monthly_revenue
            WHERE stock_id IN ({placeholders})
            ORDER BY stock_id, date DESC
            """
        ),
        params,
    ).fetchall()
    latest: dict[str, tuple[str, float | None]] = {}
    previous: dict[str, float | None] = {}
    for stock_id, dt, yoy in rows:
        sid = str(stock_id)
        if sid not in latest:
            latest[sid] = (str(dt), float(yoy) if yoy is not None else None)
        elif sid not in previous:
            previous[sid] = float(yoy) if yoy is not None else None
    yoys = [v[1] for v in latest.values() if v[1] is not None]
    if not yoys:
        return None, None
    yoys.sort()
    median = yoys[len(yoys) // 2]
    accels: list[float] = []
    for sid, (_, cur) in latest.items():
        if cur is None or sid not in previous or previous[sid] is None:
            continue
        accels.append(cur - previous[sid])
    accel = sum(accels) / len(accels) if accels else None
    return median, accel


def _tw_momentum_20d(db: Session, stock_ids: list[str]) -> float | None:
    if not stock_ids:
        return None
    placeholders = ",".join(f":s{i}" for i in range(len(stock_ids)))
    params = {f"s{i}": sid for i, sid in enumerate(stock_ids)}
    rows = db.execute(
        text(
            f"""
            SELECT stock_id, close, rn FROM (
              SELECT stock_id, close,
                     ROW_NUMBER() OVER (PARTITION BY stock_id ORDER BY date DESC) AS rn
              FROM kline_technical
              WHERE stock_id IN ({placeholders})
                AND open IS NOT NULL AND high IS NOT NULL
                AND low IS NOT NULL AND close IS NOT NULL
                AND volume IS NOT NULL
                AND open > 0 AND high > 0 AND low > 0 AND close > 0
                AND volume > 0
            )
            WHERE rn IN (1, 21)
            """
        ),
        params,
    ).fetchall()
    by_stock: dict[str, dict[int, float]] = {}
    for stock_id, close, rn in rows:
        if close is None:
            continue
        by_stock.setdefault(str(stock_id), {})[int(rn)] = float(close)
    momentums: list[float] = []
    for points in by_stock.values():
        latest = points.get(1)
        base = points.get(21)
        if latest is not None and base is not None and base > 0:
            momentums.append((latest - base) / base * 100.0)
    if not momentums:
        return None
    momentums.sort()
    return momentums[len(momentums) // 2]


def _leader_trend_summary(db: Session, segment_id: str) -> str:
    seg = segment_by_id().get(segment_id, {})
    symbols = [str(l.get("symbol") or "").lower() for l in (seg.get("leaders") or []) if l.get("symbol")]
    if not symbols:
        return "neutral"
    placeholders = ",".join(f":s{i}" for i in range(len(symbols)))
    params = {f"s{i}": s for i, s in enumerate(symbols)}
    rows = db.execute(
        text(
            f"""
            SELECT g.symbol, g.trend
            FROM global_indicator_kline g
            JOIN (
              SELECT symbol, MAX(date) AS max_date
              FROM global_indicator_kline
              WHERE symbol IN ({placeholders})
              GROUP BY symbol
            ) m ON m.symbol=g.symbol AND m.max_date=g.date
            """
        ),
        params,
    ).fetchall()
    if not rows:
        return "pending"
    trends = [str(r[1] or "neutral") for r in rows]
    down_n = sum(1 for t in trends if t in {"down", "strong_down"})
    up_n = sum(1 for t in trends if t in {"up", "strong_up"})
    if down_n >= max(2, len(trends) // 2):
        return "bearish"
    if up_n >= max(2, len(trends) // 2):
        return "bullish"
    return "neutral"


def _scan_segment_news_raw(segment_name: str) -> tuple[int, list[dict[str, str]], bool]:
    query = quote_plus(f'"{segment_name}" (漲價 OR 缺貨 OR 交期) when:14d')
    try:
        response = requests.get(
            f"https://news.google.com/rss/search?q={query}&hl=zh-TW&gl=TW&ceid=TW:zh-Hant",
            headers=_HEADERS,
            timeout=20,
        )
        response.raise_for_status()
        root = ET.fromstring(response.content)
        items: list[dict[str, str]] = []
        for node in root.findall(".//item")[:5]:
            title = str(node.findtext("title") or "").strip()
            if any(kw in title for kw in _NEWS_KEYWORDS):
                items.append(
                    {
                        "title": title,
                        "url": str(node.findtext("link") or "").strip(),
                        "published_at": str(node.findtext("pubDate") or "").strip(),
                    }
                )
        return len(items), items, False
    except Exception:
        return 0, [], True


def _scan_segment_news(segment_name: str) -> tuple[int, list[dict[str, str]]]:
    hit_count, items, _ = _scan_segment_news_raw(segment_name)
    return hit_count, items


def refresh_segment_metrics(
    db: Session,
    max_workers: int = 4,
    *,
    scan_news: bool = True,
) -> dict[str, Any]:
    ensure_transmission_tables(db)
    now = datetime.now(timezone.utc)
    latest_market_date = db.execute(
        text(
            """
            SELECT MAX(date) FROM kline_technical
            WHERE open IS NOT NULL AND high IS NOT NULL AND low IS NOT NULL AND close IS NOT NULL
              AND open > 0 AND high > 0 AND low > 0 AND close > 0 AND volume > 0
            """
        )
    ).scalar()
    snapshot_date = str(latest_market_date or now.date().isoformat())[:10]
    updated_at = now.isoformat(timespec="seconds")
    segments = load_industry_chain().get("segments") or []
    metric_rows: list[dict[str, Any]] = []
    news_rows: list[dict[str, Any]] = []
    event_rows: list[dict[str, Any]] = []
    news_failures = 0

    for seg in segments:
        seg_id = str(seg.get("id") or "").strip()
        if not seg_id:
            continue
        stock_ids = _segment_stock_ids(db, seg_id)
        yoy_median, yoy_accel = _revenue_yoy_stats(db, stock_ids)
        momentum = _tw_momentum_20d(db, stock_ids)
        leader_summary = _leader_trend_summary(db, seg_id)
        metric_rows.append(
            {
                "segment_id": seg_id,
                "date": snapshot_date,
                "revenue_yoy_median": yoy_median,
                "revenue_yoy_accel": yoy_accel,
                "tw_momentum_20d": momentum,
                "leader_trend_summary": leader_summary,
                "updated_at": updated_at,
            }
        )

    def _news_one(seg: dict[str, Any]) -> dict[str, Any]:
        seg_id = str(seg.get("id") or "")
        name = str(seg.get("name") or seg_id)
        hit_count, headlines, failed = _scan_segment_news_raw(name)
        return {
            "segment_id": seg_id,
            "date": snapshot_date,
            "hit_count": hit_count,
            "headlines_json": json.dumps(headlines, ensure_ascii=False),
            "updated_at": updated_at,
            "_failed": failed,
        }

    if scan_news:
        with ThreadPoolExecutor(max_workers=max(1, min(max_workers, 6))) as pool:
            futures = {pool.submit(_news_one, seg): seg for seg in segments}
            for future in as_completed(futures):
                try:
                    row = future.result()
                    if row.get("_failed"):
                        news_failures += 1
                    news_rows.append(row)
                except Exception:
                    news_failures += 1

    if metric_rows:
        upsert_many(db, _SEGMENT_METRICS_UPSERT, metric_rows)
    if news_rows:
        upsert_many(db, _SEGMENT_NEWS_UPSERT, [{k: v for k, v in r.items() if not k.startswith("_")} for r in news_rows])
        for row in news_rows:
            try:
                headlines = json.loads(row.get("headlines_json") or "[]")
            except Exception:
                headlines = []
            for headline in headlines if isinstance(headlines, list) else []:
                title = str(headline.get("title") or "").strip()
                source_url = str(headline.get("url") or "").strip()
                published_at = _iso_published(str(headline.get("published_at") or ""))
                event_type, direction = _event_kind(title)
                event_rows.append(
                    {
                        "event_id": hashlib.sha256(
                            f"{row['segment_id']}|{title}|{published_at[:10]}".encode("utf-8")
                        ).hexdigest()[:32],
                        "segment_id": row["segment_id"],
                        "event_type": event_type,
                        "direction": direction,
                        "title": title,
                        "source_name": "Google News RSS",
                        "source_url": source_url,
                        "published_at": published_at,
                        "effective_date": published_at[:10],
                        "confidence": 0.55,
                        "magnitude_text": "",
                        "updated_at": updated_at,
                    }
                )
        if event_rows:
            upsert_many(db, _INDUSTRY_EVENT_UPSERT, event_rows)
    db.commit()
    signal_result = refresh_segment_signals(db, snapshot_date=snapshot_date)
    return {
        "metrics_upserted": len(metric_rows),
        "news_upserted": len(news_rows),
        "events_upserted": len(event_rows),
        "signals_upserted": int(signal_result.get("signals_upserted") or 0),
        "news_failures": news_failures,
        "news_scan_enabled": bool(scan_news),
        "date": snapshot_date,
    }


def _latest_segment_metric(db: Session, segment_id: str) -> dict[str, Any]:
    row = db.execute(
        text(
            """
            SELECT date, revenue_yoy_median, revenue_yoy_accel, tw_momentum_20d, leader_trend_summary
            FROM segment_metrics
            WHERE segment_id=:sid ORDER BY date DESC LIMIT 1
            """
        ),
        {"sid": segment_id},
    ).fetchone()
    if not row:
        return {}
    return {
        "date": str(row[0]),
        "revenue_yoy_median": float(row[1]) if row[1] is not None else None,
        "revenue_yoy_accel": float(row[2]) if row[2] is not None else None,
        "tw_momentum_20d": float(row[3]) if row[3] is not None else None,
        "leader_trend_summary": str(row[4] or ""),
    }


def latest_segment_observation(
    db: Session,
    segment_id: str,
    *,
    ensure_schema: bool = True,
) -> dict[str, Any]:
    if ensure_schema:
        ensure_transmission_tables(db)
    metric = _latest_segment_metric(db, segment_id)
    news = _latest_segment_news(db, segment_id)
    return {**metric, "news_hit_count": int(news.get("hit_count") or 0)}


def latest_industry_events(
    db: Session,
    segment_id: str,
    limit: int = 5,
    *,
    ensure_schema: bool = True,
) -> list[dict[str, Any]]:
    if ensure_schema:
        ensure_transmission_tables(db)
    rows = db.execute(
        text(
            """
            SELECT event_id, event_type, direction, title, source_name, source_url,
                   published_at, effective_date, confidence, magnitude_text
            FROM industry_event
            WHERE segment_id=:sid
            ORDER BY published_at DESC
            LIMIT :lim
            """
        ),
        {"sid": segment_id, "lim": max(1, min(int(limit), 20))},
    ).fetchall()
    now = datetime.now(timezone.utc)
    out: list[dict[str, Any]] = []
    for row in rows:
        published = str(row[6] or "")
        try:
            age_days = max(0, (now - datetime.fromisoformat(published.replace("Z", "+00:00"))).days)
        except Exception:
            age_days = None
        out.append(
            {
                "event_id": str(row[0]),
                "event_type": str(row[1]),
                "direction": str(row[2]),
                "title": str(row[3]),
                "source_name": str(row[4] or ""),
                "source_url": str(row[5] or ""),
                "published_at": published,
                "effective_date": str(row[7] or ""),
                "confidence": float(row[8] or 0),
                "magnitude_text": str(row[9] or ""),
                "age_days": age_days,
                "is_stale": age_days is None or age_days > 30,
            }
        )
    return out


def _bounded_component(value: float, scale: float, limit: float) -> float:
    return max(-limit, min(limit, float(value) * scale))


def refresh_segment_signals(db: Session, snapshot_date: str | None = None) -> dict[str, Any]:
    """Persist an explainable segment signal from database-backed market components."""
    ensure_transmission_tables(db)
    date_value = str(snapshot_date or datetime.now(timezone.utc).date().isoformat())
    updated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    capital_map = segment_capital_flows(db, days=5)
    rows: list[dict[str, Any]] = []
    direction_counts = {"bullish": 0, "bearish": 0, "mixed": 0, "neutral": 0, "insufficient": 0}

    for segment_id, segment in segment_by_id().items():
        metric = _latest_segment_metric(db, segment_id)
        capital = capital_map.get(segment_id) or {}
        events = [event for event in latest_industry_events(db, segment_id, limit=8) if not event.get("is_stale")]
        drivers: list[dict[str, Any]] = []
        signal_types: list[str] = []

        def add_driver(
            driver_id: str,
            label: str,
            value: Any,
            contribution: float,
            *,
            as_of: str | None = None,
        ) -> None:
            drivers.append(
                {
                    "id": driver_id,
                    "label": label,
                    "value": value,
                    "contribution": round(float(contribution), 2),
                    "tone": "positive" if contribution > 0 else "negative" if contribution < 0 else "neutral",
                    "as_of": as_of or metric.get("date") or capital.get("as_of") or date_value,
                }
            )

        flow_intensity = capital.get("flow_intensity_pct")
        net_million = capital.get("institutional_net_million")
        if capital.get("data_status") == "ok" and flow_intensity is not None:
            contribution = _bounded_component(float(flow_intensity), 4.0, 35.0)
            add_driver("institutional_flow", "近 5 日法人資金／成交額", flow_intensity, contribution, as_of=capital.get("as_of"))
            if float(flow_intensity) >= 0.15 and float(net_million or 0) > 0:
                signal_types.append("capital_inflow")
            elif float(flow_intensity) <= -0.15 and float(net_million or 0) < 0:
                signal_types.append("capital_outflow")

        momentum = metric.get("tw_momentum_20d")
        if momentum is not None:
            contribution = _bounded_component(float(momentum), 1.25, 25.0)
            add_driver("price_momentum", "台股 20 日動能中位數", momentum, contribution)
            if float(momentum) >= 3:
                signal_types.append("momentum_up")
            elif float(momentum) <= -3:
                signal_types.append("momentum_down")

        revenue_yoy = metric.get("revenue_yoy_median")
        if revenue_yoy is not None:
            contribution = _bounded_component(float(revenue_yoy), 0.35, 15.0)
            add_driver("revenue_yoy", "最新營收 YoY 中位數", revenue_yoy, contribution)
            if float(revenue_yoy) >= 5:
                signal_types.append("revenue_up")
            elif float(revenue_yoy) <= -5:
                signal_types.append("revenue_down")

        revenue_accel = metric.get("revenue_yoy_accel")
        if revenue_accel is not None:
            add_driver(
                "revenue_acceleration",
                "營收 YoY 加速度",
                revenue_accel,
                _bounded_component(float(revenue_accel), 0.25, 10.0),
            )

        leader = str(metric.get("leader_trend_summary") or "")
        if leader in {"bullish", "bearish", "neutral"}:
            leader_score = 10.0 if leader == "bullish" else -10.0 if leader == "bearish" else 0.0
            add_driver("overseas_leader", "海外龍頭趨勢", leader, leader_score)
            if leader == "bullish":
                signal_types.append("overseas_bullish")
            elif leader == "bearish":
                signal_types.append("overseas_bearish")

        if events:
            up_count = sum(1 for event in events if event.get("direction") == "up")
            down_count = sum(1 for event in events if event.get("direction") == "down")
            event_score = max(-15.0, min(15.0, float(up_count - down_count) * 5.0))
            add_driver("supply_demand_events", "近 30 日供需事件", f"{up_count} 多 / {down_count} 空", event_score, as_of=events[0].get("effective_date"))
            signal_types.append("recent_event")
            if event_score > 0:
                signal_types.append("event_up")
            elif event_score < 0:
                signal_types.append("event_down")

        informative = [driver for driver in drivers if driver["id"] != "overseas_leader" or driver["value"] != "neutral"]
        score = round(sum(float(driver["contribution"]) for driver in drivers), 1)
        positive_n = sum(1 for driver in informative if float(driver["contribution"]) >= 3)
        negative_n = sum(1 for driver in informative if float(driver["contribution"]) <= -3)
        if len(informative) < 2:
            direction = "insufficient"
            signal_types.append("insufficient")
        elif score >= 18:
            direction = "bullish"
            signal_types.append("bullish")
        elif score <= -18:
            direction = "bearish"
            signal_types.append("bearish")
        elif positive_n and negative_n:
            direction = "mixed"
            signal_types.append("mixed")
        else:
            direction = "neutral"
            signal_types.append("neutral")
        confidence = min(0.95, 0.25 + min(5, len(informative)) * 0.12 + (0.08 if events else 0.0))
        if direction == "insufficient":
            confidence = min(confidence, 0.35)

        drivers.sort(key=lambda item: abs(float(item.get("contribution") or 0)), reverse=True)
        direction_counts[direction] += 1
        rows.append(
            {
                "segment_id": segment_id,
                "date": date_value,
                "direction": direction,
                "score": score,
                "confidence": round(confidence, 2),
                "signal_types_json": json.dumps(list(dict.fromkeys(signal_types)), ensure_ascii=False),
                "drivers_json": json.dumps(drivers[:8], ensure_ascii=False),
                "updated_at": updated_at,
            }
        )

    if rows:
        upsert_many(db, _SEGMENT_SIGNAL_UPSERT, rows)
    db.commit()
    return {"signals_upserted": len(rows), "date": date_value, "direction_counts": direction_counts}


def latest_segment_signal(
    db: Session,
    segment_id: str,
    *,
    ensure_schema: bool = True,
) -> dict[str, Any]:
    if ensure_schema:
        ensure_transmission_tables(db)
    row = db.execute(
        text(
            """
            SELECT date, direction, score, confidence, signal_types_json, drivers_json
            FROM segment_signal_snapshot
            WHERE segment_id=:sid
            ORDER BY date DESC
            LIMIT 1
            """
        ),
        {"sid": segment_id},
    ).fetchone()
    if not row:
        return {"direction": "insufficient", "score": None, "confidence": 0, "types": ["insufficient"], "drivers": []}
    try:
        signal_types = json.loads(row[4] or "[]")
    except Exception:
        signal_types = []
    try:
        drivers = json.loads(row[5] or "[]")
    except Exception:
        drivers = []
    return {
        "as_of": str(row[0]),
        "direction": str(row[1] or "insufficient"),
        "score": float(row[2]) if row[2] is not None else None,
        "confidence": float(row[3] or 0),
        "types": signal_types if isinstance(signal_types, list) else [],
        "drivers": drivers if isinstance(drivers, list) else [],
    }


def _latest_segment_news(db: Session, segment_id: str) -> dict[str, Any]:
    row = db.execute(
        text(
            """
            SELECT date, hit_count, headlines_json
            FROM segment_news_signal
            WHERE segment_id=:sid ORDER BY date DESC LIMIT 1
            """
        ),
        {"sid": segment_id},
    ).fetchone()
    if not row:
        return {"hit_count": 0, "headlines": []}
    try:
        headlines = json.loads(row[2] or "[]")
    except Exception:
        headlines = []
    return {
        "date": str(row[0]),
        "hit_count": int(row[1] or 0),
        "headlines": headlines if isinstance(headlines, list) else [],
    }


def _cached_metric(db: Session, segment_id: str, cache: Any) -> dict[str, Any]:
    if cache is not None and hasattr(cache, "segment_metric"):
        return cache.segment_metric(db, segment_id)
    return _latest_segment_metric(db, segment_id)


def _cached_news(db: Session, segment_id: str, cache: Any) -> dict[str, Any]:
    if cache is not None and hasattr(cache, "segment_news"):
        return cache.segment_news(db, segment_id)
    return _latest_segment_news(db, segment_id)


def _cached_events(
    db: Session,
    segment_id: str,
    limit: int,
    *,
    ensure_schema: bool,
    cache: Any,
) -> list[dict[str, Any]]:
    if cache is not None and hasattr(cache, "segment_events"):
        return cache.segment_events(db, segment_id, limit=limit)
    return latest_industry_events(db, segment_id, limit=limit, ensure_schema=ensure_schema)


_BOTTLENECK_FACTOR_META = {
    "supplier_concentration": ("供應集中度", 0.28),
    "qualification_barrier": ("認證與驗證摩擦", 0.24),
    "capacity_expansion_lead_time": ("擴產所需時間", 0.24),
    "substitution_difficulty": ("替代難度", 0.24),
}


def compute_segment_chokepoint(
    db: Session,
    segment_id: str,
    *,
    assume_schema_ready: bool = False,
    segment_data_cache: Any = None,
) -> dict[str, Any]:
    """Score a bottleneck from explicit structure plus fresh supply/demand evidence."""
    if segment_data_cache is not None and hasattr(segment_data_cache, "segment_chokepoint"):
        return segment_data_cache.segment_chokepoint(db, str(segment_id))
    return _compute_segment_chokepoint_uncached(
        db,
        segment_id,
        assume_schema_ready=assume_schema_ready,
        segment_data_cache=segment_data_cache,
    )


def _compute_segment_chokepoint_uncached(
    db: Session,
    segment_id: str,
    *,
    assume_schema_ready: bool = False,
    segment_data_cache: Any = None,
) -> dict[str, Any]:
    seg = segment_by_id().get(str(segment_id), {})
    raw_factors = seg.get("bottleneck_factors") or {}
    source_rows = [
        {
            "title": str(source.get("title") or "瓶頸校準來源"),
            "url": str(source.get("url") or ""),
            "type": str(source.get("type") or ""),
            "supports": list(source.get("supports") or []),
        }
        for source in (seg.get("bottleneck_evidence") or [])
        if isinstance(source, dict) and source.get("url")
    ]
    supported_factor_ids = {
        str(factor_id)
        for source in source_rows
        for factor_id in source.get("supports") or []
        if str(factor_id) in _BOTTLENECK_FACTOR_META
    }
    factors: list[dict[str, Any]] = []
    weighted = 0.0
    weight_seen = 0.0
    for factor_id, (label, weight) in _BOTTLENECK_FACTOR_META.items():
        raw = raw_factors.get(factor_id)
        if raw is None:
            continue
        value = max(0.0, min(1.0, float(raw)))
        weighted += value * weight
        weight_seen += weight
        factors.append({"id": factor_id, "label": label, "value": round(value, 2)})

    if not factors:
        return {
            "segment_id": str(segment_id),
            "score": None,
            "level": "insufficient",
            "price_outlook": "insufficient",
            "structural_score": None,
            "cyclical_score": None,
            "confidence": 0.0,
            "factors": [],
            "evidence": [],
            "sources": source_rows,
            "method": str(seg.get("bottleneck_method") or ""),
            "evidence_coverage": 0.0,
            "supported_factor_count": 0,
            "factor_count": 0,
            "as_of": None,
        }

    structural_score = round((weighted / weight_seen) * 60.0, 1) if weight_seen else 0.0
    metric = _cached_metric(db, str(segment_id), segment_data_cache)
    events = [
        event
        for event in _cached_events(
            db,
            str(segment_id),
            limit=8,
            ensure_schema=not assume_schema_ready,
            cache=segment_data_cache,
        )
        if not event.get("is_stale")
    ]
    cyclical_score = 0.0
    evidence: list[str] = []
    rising_event = False
    easing_event = False
    as_of = metric.get("date") or seg.get("bottleneck_reviewed_at")
    for event in events:
        event_type = str(event.get("event_type") or "")
        direction = str(event.get("direction") or "")
        confidence = max(0.0, min(1.0, float(event.get("confidence") or 0)))
        if event_type == "shortage" and direction == "up":
            cyclical_score += 16.0 * confidence
            rising_event = True
        elif event_type == "price_increase" and direction == "up":
            cyclical_score += 14.0 * confidence
            rising_event = True
        elif event_type == "demand_signal" and direction == "up":
            cyclical_score += 8.0 * confidence
            rising_event = True
        elif event_type in {"capacity_expansion", "price_decrease", "inventory_adjustment"} or direction == "down":
            cyclical_score -= 10.0 * max(0.4, confidence)
            easing_event = True
        title = str(event.get("title") or "").strip()
        if title and len(evidence) < 3:
            evidence.append(title)
        as_of = event.get("effective_date") or event.get("published_at") or as_of

    yoy = metric.get("revenue_yoy_median")
    accel = metric.get("revenue_yoy_accel")
    leader = str(metric.get("leader_trend_summary") or "")
    if yoy is not None and accel is not None and float(yoy) >= 15 and float(accel) >= 5:
        cyclical_score += min(10.0, 4.0 + float(accel) * 0.2)
        evidence.append(f"營收 YoY {float(yoy):.1f}% 且加速 {float(accel):.1f} 個百分點")
    if leader == "bullish":
        cyclical_score += 4.0
        evidence.append("海外指標趨勢偏多")
    elif leader == "bearish":
        cyclical_score -= 4.0
        evidence.append("海外指標趨勢偏弱")

    cyclical_score = round(max(-20.0, min(40.0, cyclical_score)), 1)
    score = int(round(max(0.0, min(100.0, structural_score + cyclical_score))))
    level = "critical" if score >= 75 else "high" if score >= 60 else "watch" if score >= 40 else "low"
    if easing_event and cyclical_score < 0:
        price_outlook = "easing"
    elif rising_event and score >= 55:
        price_outlook = "rising"
    elif structural_score >= 40:
        price_outlook = "latent"
    else:
        price_outlook = "balanced"
    notes = str(seg.get("chokepoint_notes") or "").strip()
    if notes:
        evidence.insert(0, notes)
    factor_ids = {str(factor.get("id") or "") for factor in factors}
    supported_factor_count = len(factor_ids & supported_factor_ids)
    evidence_coverage = supported_factor_count / max(1, len(factor_ids))
    structural_confidence = float(seg.get("bottleneck_review_confidence") or (0.55 if not source_rows else 0.7))
    structural_confidence *= 0.7 + 0.3 * evidence_coverage
    confidence = min(0.95, structural_confidence + (0.08 if events else 0.0) + (0.04 if yoy is not None else 0.0))
    return {
        "segment_id": str(segment_id),
        "score": score,
        "level": level,
        "price_outlook": price_outlook,
        "structural_score": structural_score,
        "cyclical_score": cyclical_score,
        "confidence": round(confidence, 2),
        "factors": factors,
        "evidence": list(dict.fromkeys(evidence))[:8],
        "sources": source_rows,
        "method": str(seg.get("bottleneck_method") or ""),
        "evidence_coverage": round(evidence_coverage, 2),
        "supported_factor_count": supported_factor_count,
        "factor_count": len(factor_ids),
        "as_of": str(as_of or "") or None,
    }


def compute_chokepoint_score(
    db: Session,
    segment_ids: list[str],
    *,
    assume_schema_ready: bool = False,
    segment_data_cache: Any = None,
) -> dict[str, Any]:
    analyses = [
        compute_segment_chokepoint(
            db,
            seg_id,
            assume_schema_ready=assume_schema_ready,
            segment_data_cache=segment_data_cache,
        )
        for seg_id in segment_ids
        if seg_id
    ]
    usable = [item for item in analyses if item.get("score") is not None]
    if not usable:
        return {
            "score": None,
            "level": "insufficient",
            "price_outlook": "insufficient",
            "confidence": 0.0,
            "evidence": [],
            "factors": [],
            "segments": analyses,
        }
    primary = max(usable, key=lambda item: int(item.get("score") or 0))
    return {**primary, "segments": analyses}


def compute_transmission(
    db: Session,
    stock_id: str,
    segments: list[dict[str, Any]],
    *,
    assume_schema_ready: bool = False,
    segment_data_cache: Any = None,
) -> list[dict[str, Any]]:
    if not segments:
        return []
    seg_map = segment_by_id()
    primary = next((s for s in segments if s.get("is_primary")), segments[0])
    primary_id = str(primary.get("id") or "")
    primary_seg = seg_map.get(primary_id, {})
    pricing_power = str(primary_seg.get("pricing_power") or primary.get("pricing_power") or "")
    pricing_level = str(
        primary_seg.get("pricing_power_level") or primary.get("pricing_power_level") or "medium"
    ).lower()
    if segment_data_cache is not None and hasattr(segment_data_cache, "transmission_for_primary"):
        return segment_data_cache.transmission_for_primary(
            db,
            primary_id,
            pricing_power,
            pricing_level,
        )
    return _compute_transmission_for_primary(
        db,
        primary_id,
        pricing_power,
        pricing_level,
        assume_schema_ready=assume_schema_ready,
        segment_data_cache=segment_data_cache,
    )


def _compute_transmission_for_primary(
    db: Session,
    primary_id: str,
    pricing_power: str,
    pricing_level: str,
    *,
    assume_schema_ready: bool = False,
    segment_data_cache: Any = None,
) -> list[dict[str, Any]]:
    seg_map = segment_by_id()
    primary_seg = seg_map.get(primary_id, {})
    conclusions: list[dict[str, Any]] = []
    seen_types: set[str] = set()

    paths = relation_paths_to(primary_id, max_hops=2)
    for path in paths[:12]:
        up_id = path[0]
        up_seg = seg_map.get(up_id, {})
        up_name = str(up_seg.get("name") or up_id)
        metric = _cached_metric(db, up_id, segment_data_cache)
        news = _cached_news(db, up_id, segment_data_cache)
        events = [
            event
            for event in _cached_events(
                db,
                up_id,
                limit=5,
                ensure_schema=not assume_schema_ready,
                cache=segment_data_cache,
            )
            if not event.get("is_stale")
        ]
        leader = str(metric.get("leader_trend_summary") or "")
        yoy = metric.get("revenue_yoy_median")
        momentum = metric.get("tw_momentum_20d")
        path_names = [str(seg_map.get(seg_id, {}).get("name") or seg_id) for seg_id in path]
        path_label = " → ".join(path_names)
        sources = [
            {
                "title": event.get("title"),
                "url": event.get("source_url"),
                "published_at": event.get("published_at"),
            }
            for event in events[:3]
        ]

        if leader in {"bearish", "down", "strong_down"} or (momentum is not None and momentum <= -8):
            ctype = "momentum_drag"
            if ctype not in seen_types:
                evidence = []
                if leader == "bearish":
                    evidence.append(f"上游 {up_name} 海外龍頭趨勢偏空")
                if momentum is not None and momentum <= -8:
                    evidence.append(f"上游 {up_name} 台股 20 日動能 {momentum:.1f}%")
                if evidence:
                    conclusions.append(
                        {
                            "type": ctype,
                            "direction": "upstream_bearish",
                            "impact": "上游動能偏弱，可能壓抑同鏈毛利與接單能見度",
                            "evidence": evidence,
                            "path": path,
                            "path_label": path_label,
                            "confidence": 0.6,
                            "as_of": metric.get("date"),
                            "sources": sources,
                        }
                    )
                    seen_types.add(ctype)

        pressure_signals = 0
        pressure_evidence: list[str] = []
        pressure_events = [
            event for event in events if event.get("event_type") in {"price_increase", "shortage"}
        ]
        if pressure_events:
            pressure_signals += 2
            pressure_evidence.extend(
                f"{up_name}：{event.get('title')}" for event in pressure_events[:2]
            )
        elif news.get("hit_count", 0) >= 1:
            pressure_signals += 1
            pressure_evidence.append(f"上游 {up_name} 近 14 日漲價/缺貨新聞 {news['hit_count']} 則")
        if yoy is not None and yoy >= 15:
            pressure_signals += 1
            pressure_evidence.append(f"上游 {up_name} 營收 YoY 中位數 {yoy:.1f}%")
        if leader == "bullish":
            pressure_signals += 1
            pressure_evidence.append(f"上游 {up_name} 海外龍頭趨勢偏多")

        if pressure_signals >= 2:
            common = {
                "direction": "upstream_rising",
                "evidence": pressure_evidence,
                "path": path,
                "path_label": path_label,
                "confidence": min(0.95, 0.35 + pressure_signals * 0.12),
                "as_of": (pressure_events[0].get("published_at") if pressure_events else metric.get("date")),
                "sources": sources,
                "pricing_power_level": pricing_level,
            }
            if pricing_level in {"weak", "low"} and "cost_pressure" not in seen_types:
                conclusions.append(
                    {
                        **common,
                        "type": "cost_pressure",
                        "impact": "上游成本/供給壓力偏高，議價力偏弱時毛利可能承壓",
                    }
                )
                seen_types.add("cost_pressure")
            elif pricing_level in {"strong", "high"} and "pass_through" not in seen_types:
                conclusions.append(
                    {
                        **common,
                        "type": "pass_through",
                        "impact": "上游漲價環境下，較高議價力有助部分轉嫁成本",
                        "evidence": pressure_evidence + [f"自身議價力：{pricing_power}"],
                    }
                )
                seen_types.add("pass_through")
            elif "cost_pressure" not in seen_types:
                conclusions.append(
                    {
                        **common,
                        "type": "cost_pressure",
                        "impact": "上游成本升溫；中等議價力能否轉嫁仍需觀察毛利率與報價",
                    }
                )
                seen_types.add("cost_pressure")

    primary_metric = _cached_metric(db, primary_id, segment_data_cache)
    primary_events = [
        event
        for event in _cached_events(
            db,
            primary_id,
            limit=5,
            ensure_schema=not assume_schema_ready,
            cache=segment_data_cache,
        )
        if not event.get("is_stale")
    ]
    demand_events = [
        event for event in primary_events if event.get("event_type") == "demand_signal" and event.get("direction") == "up"
    ]
    if demand_events and "demand_pull" not in seen_types:
        event = demand_events[0]
        conclusions.append(
            {
                "type": "demand_pull",
                "direction": "demand_rising",
                "impact": "需求訊號轉強，若供給調整較慢，可能改善接單與報價能見度",
                "evidence": [str(event.get("title") or "需求成長訊號")],
                "path": [primary_id],
                "path_label": str(primary_seg.get("name") or primary_id),
                "confidence": float(event.get("confidence") or 0.5),
                "as_of": event.get("published_at"),
                "sources": [{"title": event.get("title"), "url": event.get("source_url"), "published_at": event.get("published_at")}],
                "pricing_power_level": pricing_level,
            }
        )
        seen_types.add("demand_pull")

    if not conclusions and primary_id:
        momentum = primary_metric.get("tw_momentum_20d")
        if momentum is not None:
            conclusions.append(
                {
                    "type": "neutral",
                    "direction": "insufficient_upstream",
                    "impact": "暫無足夠上游傳導訊號，僅觀察自身族群動能",
                    "evidence": [f"{primary_seg.get('name', primary_id)} 台股 20 日動能 {momentum:.1f}%"],
                    "path": [primary_id],
                    "path_label": str(primary_seg.get("name") or primary_id),
                    "confidence": 0.35,
                    "as_of": primary_metric.get("date"),
                    "sources": [],
                    "pricing_power_level": pricing_level,
                }
            )
        else:
            conclusions.append(
                {
                    "type": "insufficient",
                    "direction": "unknown",
                    "impact": "尚無足夠且新鮮的公開事件可判定價格傳導",
                    "evidence": [],
                    "path": [primary_id],
                    "path_label": str(primary_seg.get("name") or primary_id),
                    "confidence": 0.0,
                    "as_of": None,
                    "sources": [],
                    "pricing_power_level": pricing_level,
                }
            )
    return conclusions[:4]


def transmission_for_stock(
    db: Session,
    stock_id: str,
    *,
    assume_schema_ready: bool = False,
    segments: list[dict[str, Any]] | None = None,
    segment_data_cache: Any = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    raw_segments = (
        segments
        if segments is not None
        else get_stock_segments(
            db,
            stock_id,
            ensure_schema=not assume_schema_ready,
        )
    )
    formal_segments = [
        segment
        for segment in raw_segments
        if not segment_membership_is_display_only(segment)
    ]
    segment_ids = [str(s.get("id") or "") for s in formal_segments if s.get("id")]
    if segment_data_cache is not None:
        return compute_transmission(
            db,
            stock_id,
            formal_segments,
            assume_schema_ready=assume_schema_ready,
            segment_data_cache=segment_data_cache,
        ), compute_chokepoint_score(
            db,
            segment_ids,
            assume_schema_ready=assume_schema_ready,
            segment_data_cache=segment_data_cache,
        )
    return compute_transmission(
        db,
        stock_id,
        formal_segments,
        assume_schema_ready=assume_schema_ready,
    ), compute_chokepoint_score(
        db,
        segment_ids,
        assume_schema_ready=assume_schema_ready,
    )
