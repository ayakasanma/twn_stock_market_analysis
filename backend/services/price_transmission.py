from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote_plus

import requests
from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.services.bulk_write import upsert_many
from backend.services.industry_taxonomy import get_stock_segments, load_industry_chain, segment_by_id


_HEADERS = {"User-Agent": "Mozilla/5.0 stock-analysis-data-loader"}
_NEWS_KEYWORDS = ("漲價", "缺貨", "交期", "供不應求", "調漲")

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


def _segment_stock_ids(db: Session, segment_id: str) -> list[str]:
    rows = db.execute(
        text("SELECT stock_id FROM stock_segment_map WHERE segment_id=:sid"),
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
            SELECT k.stock_id, k.close
            FROM kline_technical k
            JOIN (
              SELECT stock_id, MAX(date) AS max_date
              FROM kline_technical
              WHERE stock_id IN ({placeholders})
              GROUP BY stock_id
            ) m ON m.stock_id=k.stock_id AND m.max_date=k.date
            """
        ),
        params,
    ).fetchall()
    momentums: list[float] = []
    for stock_id, close in rows:
        hist = db.execute(
            text(
                """
                SELECT close FROM kline_technical
                WHERE stock_id=:sid
                ORDER BY date DESC LIMIT 21
                """
            ),
            {"sid": str(stock_id)},
        ).fetchall()
        if len(hist) < 21:
            continue
        latest = float(hist[0][0] or 0)
        base = float(hist[-1][0] or 0)
        if base > 0:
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
            SELECT symbol, trend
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


def _scan_segment_news(segment_name: str) -> tuple[int, list[dict[str, str]]]:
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
        return len(items), items
    except Exception:
        return 0, []


def refresh_segment_metrics(db: Session, max_workers: int = 4) -> dict[str, Any]:
    ensure_transmission_tables(db)
    now = datetime.now(timezone.utc)
    snapshot_date = now.date().isoformat()
    updated_at = now.isoformat(timespec="seconds")
    segments = load_industry_chain().get("segments") or []
    metric_rows: list[dict[str, Any]] = []
    news_rows: list[dict[str, Any]] = []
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
        hit_count, headlines = _scan_segment_news(name)
        return {
            "segment_id": seg_id,
            "date": snapshot_date,
            "hit_count": hit_count,
            "headlines_json": json.dumps(headlines, ensure_ascii=False),
            "updated_at": updated_at,
            "_failed": False,
        }

    with ThreadPoolExecutor(max_workers=max(1, min(max_workers, 6))) as pool:
        futures = {pool.submit(_news_one, seg): seg for seg in segments}
        for future in as_completed(futures):
            try:
                news_rows.append(future.result())
            except Exception:
                news_failures += 1

    if metric_rows:
        upsert_many(db, _SEGMENT_METRICS_UPSERT, metric_rows)
    if news_rows:
        upsert_many(db, _SEGMENT_NEWS_UPSERT, [{k: v for k, v in r.items() if not k.startswith("_")} for r in news_rows])
    db.commit()
    return {
        "metrics_upserted": len(metric_rows),
        "news_upserted": len(news_rows),
        "news_failures": news_failures,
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


def compute_chokepoint_score(db: Session, segment_ids: list[str]) -> dict[str, Any]:
    if not segment_ids:
        return {"score": 0, "evidence": []}
    score = 0.0
    evidence: list[str] = []
    seg_map = segment_by_id()
    for seg_id in segment_ids:
        seg = seg_map.get(seg_id, {})
        notes = str(seg.get("chokepoint_notes") or "").strip()
        if notes:
            score += 8
            evidence.append(f"{seg.get('name', seg_id)}：{notes}")
        metric = _latest_segment_metric(db, seg_id)
        news = _latest_segment_news(db, seg_id)
        yoy = metric.get("revenue_yoy_median")
        accel = metric.get("revenue_yoy_accel")
        momentum = metric.get("tw_momentum_20d")
        leader = metric.get("leader_trend_summary")
        if yoy is not None and yoy >= 15:
            score += 12
            evidence.append(f"{seg.get('name', seg_id)} 族群營收 YoY 中位數 {yoy:.1f}%")
        if accel is not None and accel >= 5:
            score += 10
            evidence.append(f"{seg.get('name', seg_id)} 營收 YoY 加速 {accel:.1f} 個百分點")
        if momentum is not None and momentum >= 8:
            score += 10
            evidence.append(f"{seg.get('name', seg_id)} 台股 20 日動能中位數 {momentum:.1f}%")
        if leader == "bullish":
            score += 12
            evidence.append(f"{seg.get('name', seg_id)} 海外龍頭趨勢偏多")
        if news.get("hit_count", 0) >= 1:
            score += min(15, 5 * int(news["hit_count"]))
            for h in (news.get("headlines") or [])[:2]:
                title = str(h.get("title") or "").strip()
                if title:
                    evidence.append(f"新聞：{title}")
    return {"score": min(100, int(round(score))), "evidence": evidence[:8]}


def _weak_pricing(power: str) -> bool:
    weak_tokens = ("弱", "受限", "薄", "周期", "競爭", "規模但", "原廠", "庫存")
    return any(t in power for t in weak_tokens)


def _strong_pricing(power: str) -> bool:
    strong_tokens = ("壟斷", "認證", "差異化", "稀缺", "高階", "技術", "平台")
    return any(t in power for t in strong_tokens)


def compute_transmission(db: Session, stock_id: str, segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not segments:
        return []
    seg_map = segment_by_id()
    primary = next((s for s in segments if s.get("is_primary")), segments[0])
    primary_id = str(primary.get("id") or "")
    primary_seg = seg_map.get(primary_id, {})
    pricing_power = str(primary_seg.get("pricing_power") or primary.get("pricing_power") or "")
    conclusions: list[dict[str, Any]] = []
    seen_types: set[str] = set()

    upstream_ids: list[str] = []
    for seg in segments:
        upstream_ids.extend(seg_map.get(str(seg.get("id") or ""), {}).get("upstream") or [])
    upstream_ids = list(dict.fromkeys(upstream_ids))

    for up_id in upstream_ids[:6]:
        up_seg = seg_map.get(up_id, {})
        up_name = str(up_seg.get("name") or up_id)
        metric = _latest_segment_metric(db, up_id)
        news = _latest_segment_news(db, up_id)
        leader = str(metric.get("leader_trend_summary") or "")
        yoy = metric.get("revenue_yoy_median")
        momentum = metric.get("tw_momentum_20d")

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
                        }
                    )
                    seen_types.add(ctype)

        pressure_signals = 0
        pressure_evidence: list[str] = []
        if news.get("hit_count", 0) >= 1:
            pressure_signals += 1
            pressure_evidence.append(f"上游 {up_name} 近 14 日漲價/缺貨新聞 {news['hit_count']} 則")
        if yoy is not None and yoy >= 15:
            pressure_signals += 1
            pressure_evidence.append(f"上游 {up_name} 營收 YoY 中位數 {yoy:.1f}%")
        if leader == "bullish":
            pressure_signals += 1
            pressure_evidence.append(f"上游 {up_name} 海外龍頭趨勢偏多")

        if pressure_signals >= 2:
            if _weak_pricing(pricing_power) and "cost_pressure" not in seen_types:
                conclusions.append(
                    {
                        "type": "cost_pressure",
                        "direction": "upstream_rising",
                        "impact": "上游成本/供給壓力偏高，議價力偏弱時毛利可能承壓",
                        "evidence": pressure_evidence,
                    }
                )
                seen_types.add("cost_pressure")
            elif _strong_pricing(pricing_power) and "pass_through" not in seen_types:
                conclusions.append(
                    {
                        "type": "pass_through",
                        "direction": "upstream_rising",
                        "impact": "上游漲價環境下，較高議價力有助部分轉嫁成本",
                        "evidence": pressure_evidence + [f"自身議價力：{pricing_power}"],
                    }
                )
                seen_types.add("pass_through")

    if not conclusions and primary_id:
        metric = _latest_segment_metric(db, primary_id)
        momentum = metric.get("tw_momentum_20d")
        if momentum is not None:
            conclusions.append(
                {
                    "type": "neutral",
                    "direction": "insufficient_upstream",
                    "impact": "暫無足夠上游傳導訊號，僅觀察自身族群動能",
                    "evidence": [f"{primary_seg.get('name', primary_id)} 台股 20 日動能 {momentum:.1f}%"],
                }
            )
    return conclusions[:4]


def transmission_for_stock(db: Session, stock_id: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    segments = get_stock_segments(db, stock_id)
    segment_ids = [str(s.get("id") or "") for s in segments if s.get("id")]
    return compute_transmission(db, stock_id, segments), compute_chokepoint_score(db, segment_ids)
