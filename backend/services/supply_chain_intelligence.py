from __future__ import annotations

import json
import statistics
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from threading import Lock
from typing import Any
from urllib.parse import quote_plus

import requests
from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.services.bulk_write import upsert_many
from backend.services.industry_taxonomy import (
    ensure_stock_segment_map_table,
    get_segment_stocks,
    get_stock_segments,
    load_industry_chain,
    relation_paths_to,
    segment_membership_is_display_only,
    segment_by_id,
)
from backend.services.company_profile import company_profile_for_stock
from backend.services.price_transmission import (
    ensure_transmission_tables,
    latest_industry_events,
    latest_segment_observation,
    transmission_for_stock,
)


_HEADERS = {"User-Agent": "Mozilla/5.0 stock-analysis-data-loader"}

_SNAPSHOT_UPSERT = """
INSERT INTO global_indicator_snapshot(
  date, symbol, name, price, change_pct, currency, market_time,
  headlines_json, updated_at
)
VALUES(
  :date, :symbol, :name, :price, :change_pct, :currency, :market_time,
  :headlines_json, :updated_at
)
ON CONFLICT(date, symbol) DO UPDATE SET
  name=excluded.name, price=excluded.price, change_pct=excluded.change_pct,
  currency=excluded.currency, market_time=excluded.market_time,
  headlines_json=excluded.headlines_json, updated_at=excluded.updated_at
"""

_KLINE_UPSERT = """
INSERT INTO global_indicator_kline(
  symbol, date, name, market, currency, open, high, low, close, volume, ret_5d, ret_20d, ret_60d,
  ma20, ma60, drawdown_60d, consecutive_down_weeks, trend, updated_at
)
VALUES(
  :symbol, :date, :name, :market, :currency, :open, :high, :low, :close, :volume, :ret_5d, :ret_20d, :ret_60d,
  :ma20, :ma60, :drawdown_60d, :consecutive_down_weeks, :trend, :updated_at
)
ON CONFLICT(symbol, date) DO UPDATE SET
  name=excluded.name, market=excluded.market, currency=excluded.currency,
  open=excluded.open, high=excluded.high, low=excluded.low,
  close=excluded.close, volume=excluded.volume,
  ret_5d=excluded.ret_5d, ret_20d=excluded.ret_20d, ret_60d=excluded.ret_60d,
  ma20=excluded.ma20, ma60=excluded.ma60, drawdown_60d=excluded.drawdown_60d,
  consecutive_down_weeks=excluded.consecutive_down_weeks,
  trend=excluded.trend, updated_at=excluded.updated_at
"""


def ensure_global_indicator_kline_table(db: Session) -> None:
    db.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS global_indicator_kline (
              symbol TEXT NOT NULL,
              date TEXT NOT NULL,
              name TEXT,
              market TEXT,
              currency TEXT,
              open REAL,
              high REAL,
              low REAL,
              close REAL,
              volume REAL,
              ret_5d REAL,
              ret_20d REAL,
              ret_60d REAL,
              ma20 REAL,
              ma60 REAL,
              drawdown_60d REAL,
              consecutive_down_weeks INTEGER,
              trend TEXT,
              updated_at TEXT,
              PRIMARY KEY (symbol, date)
            )
            """
        )
    )
    columns = {str(row[1]) for row in db.execute(text("PRAGMA table_info(global_indicator_kline)")).fetchall()}
    for name, typ in [
        ("name", "TEXT"),
        ("market", "TEXT"),
        ("currency", "TEXT"),
        ("open", "REAL"),
        ("high", "REAL"),
        ("low", "REAL"),
    ]:
        if name not in columns:
            db.execute(text(f"ALTER TABLE global_indicator_kline ADD COLUMN {name} {typ}"))


def _normalize_symbol(symbol: str) -> str:
    return str(symbol or "").strip().lower()


def _all_leaders() -> list[tuple[str, str, str, str]]:
    """Return (symbol, display_name, news_query, market) for each unique leader."""
    leaders: list[tuple[str, str, str, str]] = []
    seen: set[str] = set()
    for seg in load_industry_chain().get("segments") or []:
        for leader in seg.get("leaders") or []:
            symbol = _normalize_symbol(str(leader.get("symbol") or ""))
            name = str(leader.get("name") or symbol).strip()
            news_query = str(leader.get("news_query") or name).strip() or name
            market = str(leader.get("market") or "GLOBAL").strip().upper()
            if symbol and market != "TW" and symbol not in seen:
                leaders.append((symbol, name, news_query, market))
                seen.add(symbol)
    return leaders


def _pct_return(closes: list[float], days: int) -> float | None:
    if len(closes) <= days or days <= 0:
        return None
    base = closes[-days - 1]
    latest = closes[-1]
    if base <= 0:
        return None
    return (latest - base) / base * 100.0


def _moving_average(values: list[float], window: int) -> float | None:
    if len(values) < window:
        return None
    return statistics.mean(values[-window:])


def _weekly_closes(timestamps: list[int], closes: list[float]) -> list[float]:
    if not timestamps or not closes:
        return []
    weekly: dict[str, float] = {}
    for ts, close in zip(timestamps, closes):
        dt = datetime.fromtimestamp(int(ts), tz=timezone.utc)
        key = f"{dt.isocalendar().year}-W{dt.isocalendar().week:02d}"
        weekly[key] = float(close)
    return [weekly[k] for k in sorted(weekly.keys())]


def _consecutive_down_weeks(weekly: list[float]) -> int:
    if len(weekly) < 2:
        return 0
    count = 0
    for i in range(len(weekly) - 1, 0, -1):
        if weekly[i] < weekly[i - 1]:
            count += 1
        else:
            break
    return count


def classify_trend(
    closes: list[float],
    *,
    timestamps: list[int] | None = None,
) -> dict[str, Any]:
    if len(closes) < 5:
        return {
            "trend": "neutral",
            "ret_5d": None,
            "ret_20d": None,
            "ret_60d": None,
            "ma20": None,
            "ma60": None,
            "drawdown_60d": None,
            "consecutive_down_weeks": 0,
        }
    ret_5 = _pct_return(closes, 5)
    ret_20 = _pct_return(closes, 20) if len(closes) > 20 else None
    ret_60 = _pct_return(closes, 60) if len(closes) > 60 else None
    ma20 = _moving_average(closes, 20)
    ma60 = _moving_average(closes, 60)
    latest = closes[-1]
    window = closes[-60:] if len(closes) >= 60 else closes
    peak = max(window) if window else latest
    drawdown = (latest - peak) / peak * 100.0 if peak > 0 else None
    weekly = _weekly_closes(timestamps or [], closes) if timestamps else []
    down_weeks = _consecutive_down_weeks(weekly)

    trend = "neutral"
    if ret_20 is not None and ret_60 is not None and ma20 and ma60:
        if ret_20 >= 10 and ret_60 >= 15 and latest >= ma20 >= ma60:
            trend = "strong_up"
        elif ret_20 >= 3 and latest >= ma20:
            trend = "up"
        elif ret_20 <= -10 and ret_60 <= -15 and latest <= ma20 <= ma60:
            trend = "strong_down"
        elif ret_20 <= -3 and latest <= ma20:
            trend = "down"
        elif down_weeks >= 3 and (ret_20 or 0) <= 0:
            trend = "down"
    elif ret_5 is not None:
        if ret_5 >= 5:
            trend = "up"
        elif ret_5 <= -5:
            trend = "down"

    return {
        "trend": trend,
        "ret_5d": ret_5,
        "ret_20d": ret_20,
        "ret_60d": ret_60,
        "ma20": ma20,
        "ma60": ma60,
        "drawdown_60d": drawdown,
        "consecutive_down_weeks": down_weeks,
    }


def _yahoo_history(symbol: str, history_range: str = "6mo") -> dict[str, Any]:
    yahoo_symbol = str(symbol).upper()
    last_error: Exception | None = None
    for attempt in range(3):
        host = "query2.finance.yahoo.com" if attempt % 2 == 0 else "query1.finance.yahoo.com"
        try:
            response = requests.get(
                f"https://{host}/v8/finance/chart/{quote_plus(yahoo_symbol)}?range={history_range}&interval=1d",
                headers=_HEADERS,
                timeout=30,
            )
            response.raise_for_status()
            result = (response.json().get("chart", {}).get("result") or [None])[0] or {}
            timestamps = result.get("timestamp") or []
            quote = (result.get("indicators", {}).get("quote") or [{}])[0]
            fields = {key: quote.get(key) or [] for key in ("open", "high", "low", "close", "volume")}
            rows: list[dict[str, Any]] = []
            for idx, raw_ts in enumerate(timestamps):
                raw_close = fields["close"][idx] if idx < len(fields["close"]) else None
                if raw_ts is None or raw_close is None:
                    continue
                close = float(raw_close)
                row = {"timestamp": int(raw_ts), "close": close}
                for key in ("open", "high", "low"):
                    raw_value = fields[key][idx] if idx < len(fields[key]) else None
                    row[key] = float(raw_value) if raw_value is not None else close
                raw_volume = fields["volume"][idx] if idx < len(fields["volume"]) else None
                row["volume"] = float(raw_volume) if raw_volume is not None else None
                rows.append(row)
            if not rows:
                raise ValueError(f"no price history for {yahoo_symbol}")
            currency = str(result.get("meta", {}).get("currency") or "USD")
            return {"rows": rows, "currency": currency}
        except Exception as exc:
            last_error = exc
            time.sleep(0.4 * (attempt + 1))
    raise ValueError(str(last_error or f"no price history for {yahoo_symbol}"))


def _news(symbol: str, name: str) -> list[dict[str, str]]:
    query = quote_plus(f'"{name}" stock when:7d')
    response = requests.get(
        f"https://news.google.com/rss/search?q={query}&hl=en-US&gl=US&ceid=US:en",
        headers=_HEADERS,
        timeout=30,
    )
    response.raise_for_status()
    root = ET.fromstring(response.content)
    items: list[dict[str, str]] = []
    for node in root.findall(".//item")[:3]:
        items.append(
            {
                "title": str(node.findtext("title") or "").strip(),
                "url": str(node.findtext("link") or "").strip(),
                "published_at": str(node.findtext("pubDate") or "").strip(),
            }
        )
    return items


def refresh_global_indicators(
    db: Session,
    max_workers: int = 6,
    *,
    full_history: bool = False,
) -> dict[str, Any]:
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    ensure_global_indicator_kline_table(db)
    results: list[dict[str, Any]] = []
    kline_rows: list[dict[str, Any]] = []
    failures: list[dict[str, str]] = []

    history_counts = {
        str(row[0]): int(row[1] or 0)
        for row in db.execute(text("SELECT symbol, COUNT(*) FROM global_indicator_kline GROUP BY symbol")).fetchall()
    }

    def _one(symbol: str, name: str, news_query: str, market: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        history_range = "5y" if full_history or history_counts.get(symbol, 0) < 240 else "6mo"
        history = _yahoo_history(symbol, history_range=history_range)
        raw_rows = history["rows"]
        currency = str(history["currency"])
        timestamps = [int(row["timestamp"]) for row in raw_rows]
        closes = [float(row["close"]) for row in raw_rows]
        trend_data = classify_trend(closes, timestamps=timestamps)
        latest_ts = timestamps[-1] if timestamps else int(datetime.now(timezone.utc).timestamp())
        snapshot_date = datetime.fromtimestamp(latest_ts, tz=timezone.utc).date().isoformat()
        price = closes[-1]
        previous = closes[-2] if len(closes) >= 2 else None
        change_pct = (price - previous) / previous * 100.0 if previous else None
        try:
            headlines = _news(symbol, news_query or name)
        except Exception:
            headlines = []
        snapshot = {
            "date": snapshot_date,
            "symbol": _normalize_symbol(symbol),
            "name": name,
            "price": price,
            "change_pct": change_pct,
            "currency": currency,
            "market_time": snapshot_date,
            "headlines_json": json.dumps(headlines, ensure_ascii=False),
            "updated_at": now,
        }
        kline: list[dict[str, Any]] = []
        cumulative = [0.0]
        for close in closes:
            cumulative.append(cumulative[-1] + close)
        for idx, raw in enumerate(raw_rows):
            latest = idx == len(raw_rows) - 1
            count20 = min(20, idx + 1)
            count60 = min(60, idx + 1)
            ma20 = (cumulative[idx + 1] - cumulative[idx + 1 - count20]) / count20 if count20 == 20 else None
            ma60 = (cumulative[idx + 1] - cumulative[idx + 1 - count60]) / count60 if count60 == 60 else None
            kline.append(
                {
                    "symbol": _normalize_symbol(symbol),
                    "date": datetime.fromtimestamp(int(raw["timestamp"]), tz=timezone.utc).date().isoformat(),
                    "name": name,
                    "market": market,
                    "currency": currency,
                    "open": raw["open"],
                    "high": raw["high"],
                    "low": raw["low"],
                    "close": raw["close"],
                    "volume": raw["volume"],
                    "ret_5d": trend_data.get("ret_5d") if latest else None,
                    "ret_20d": trend_data.get("ret_20d") if latest else None,
                    "ret_60d": trend_data.get("ret_60d") if latest else None,
                    "ma20": ma20,
                    "ma60": ma60,
                    "drawdown_60d": trend_data.get("drawdown_60d") if latest else None,
                    "consecutive_down_weeks": trend_data.get("consecutive_down_weeks") if latest else 0,
                    "trend": trend_data.get("trend") if latest else None,
                    "updated_at": now,
                }
            )
        return snapshot, kline

    with ThreadPoolExecutor(max_workers=max(1, min(max_workers, 8))) as pool:
        futures = {
            pool.submit(_one, symbol, name, news_query, market): (symbol, name)
            for symbol, name, news_query, market in _all_leaders()
        }
        for future in as_completed(futures):
            symbol, _ = futures[future]
            try:
                snapshot, kline = future.result()
                results.append(snapshot)
                kline_rows.extend(kline)
            except Exception as exc:
                failures.append({"symbol": symbol, "error": str(exc)[:200]})
    if results:
        upsert_many(db, _SNAPSHOT_UPSERT, results)
    if kline_rows:
        upsert_many(db, _KLINE_UPSERT, kline_rows)
    if results or kline_rows:
        db.commit()
    return {
        "rows_upserted": len(results),
        "kline_upserted": len(kline_rows),
        "failed_count": len(failures),
        "failed": failures,
    }


def _theme_row(db: Session, stock_id: str) -> dict[str, Any]:
    row = db.execute(
        text(
            """
            SELECT c.name, c.industry, c.precise_group, c.hot_tags
            FROM stock_theme_cache c WHERE c.stock_id=:sid
            """
        ),
        {"sid": stock_id},
    ).fetchone()
    if not row:
        row = db.execute(
            text("SELECT name, industry, industry, '[]' FROM stock_basic WHERE stock_id=:sid"),
            {"sid": stock_id},
        ).fetchone()
    if not row:
        return {"name": "", "industry": "", "precise_group": "", "tags": []}
    try:
        tags = json.loads(row[3] or "[]")
    except Exception:
        tags = []
    return {
        "name": str(row[0] or ""),
        "industry": str(row[1] or ""),
        "precise_group": str(row[2] or ""),
        "tags": tags if isinstance(tags, list) else [],
    }


def _latest_leaders(
    db: Session,
    segment_ids: list[str],
    *,
    ensure_schema: bool = True,
) -> list[dict[str, Any]]:
    if ensure_schema:
        ensure_global_indicator_kline_table(db)
    seg_map = segment_by_id()
    # Preserve first role/segment for each symbol in the requested order.
    leaders: list[tuple[str, str, str, str]] = []
    seen: set[str] = set()
    for seg_id in segment_ids:
        seg = seg_map.get(seg_id, {})
        seg_name = str(seg.get("name") or seg_id)
        for leader in seg.get("leaders") or []:
            symbol = _normalize_symbol(str(leader.get("symbol") or ""))
            name = str(leader.get("name") or symbol)
            role = str(leader.get("role") or "").strip()
            market = str(leader.get("market") or "GLOBAL").strip().upper()
            if symbol and symbol not in seen:
                leaders.append((symbol, name, role, seg_name, market))
                seen.add(symbol)
    out: list[dict[str, Any]] = []
    for symbol, fallback_name, role, seg_name, market in leaders:
        row = db.execute(
            text(
                """
                SELECT g.date, g.symbol, s.name, g.close, s.change_pct, s.currency,
                       s.market_time, s.headlines_json,
                       g.ret_20d, g.ret_60d, g.trend, g.drawdown_60d, g.consecutive_down_weeks,
                       COALESCE(g.market, :market)
                FROM global_indicator_kline g
                LEFT JOIN global_indicator_snapshot s
                  ON s.symbol=g.symbol AND s.date=g.date
                WHERE g.symbol=:symbol
                ORDER BY g.date DESC LIMIT 1
                """
            ),
            {"symbol": symbol, "market": market},
        ).fetchone()
        if not row:
            out.append(
                {
                    "symbol": symbol.upper(),
                    "name": fallback_name,
                    "role": role,
                    "segment_name": seg_name,
                    "market": market,
                    "status": "pending_refresh",
                    "headlines": [],
                }
            )
            continue
        try:
            headlines = json.loads(row[7] or "[]")
        except Exception:
            headlines = []
        out.append(
            {
                "date": str(row[0]),
                "symbol": str(row[1]).upper(),
                "name": str(row[2] or fallback_name),
                "role": role,
                "segment_name": seg_name,
                "market": str(row[13] or market).upper(),
                "price": float(row[3]) if row[3] is not None else None,
                "change_pct": float(row[4]) if row[4] is not None else None,
                "currency": str(row[5] or ""),
                "market_time": str(row[6] or row[0]),
                "ret_20d": float(row[8]) if row[8] is not None else None,
                "ret_60d": float(row[9]) if row[9] is not None else None,
                "trend": str(row[10] or "neutral"),
                "drawdown_60d": float(row[11]) if row[11] is not None else None,
                "consecutive_down_weeks": int(row[12] or 0),
                "headlines": headlines if isinstance(headlines, list) else [],
            }
        )
    return out


def _segment_groups(segment_ids: list[str]) -> list[dict[str, str]]:
    seg_map = segment_by_id()
    return [
        {
            "id": sid,
            "name": str(seg_map.get(sid, {}).get("name") or sid),
        }
        for sid in segment_ids
        if sid
    ]


class SupplyChainExportCache:
    """Per-export cache for segment & stock metadata shared across all stock analyses.

    The dynamic API keeps its defensive lazy-schema checks.  A static export,
    however, prepares the schema once and preloads market-wide themes, segment
    memberships, company profiles, peers, leaders, metrics, news, events,
    chokepoints, and upstream transmission conclusions so the per-stock hot
    path executes zero redundant supply-chain SQL queries.
    """

    def __init__(
        self,
        *,
        themes_by_stock: dict[str, dict[str, Any]] | None = None,
        segments_by_stock: dict[str, list[dict[str, Any]]] | None = None,
        company_profiles: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self._segment_common: dict[str, dict[str, Any]] = {}
        self._segment_metric: dict[str, dict[str, Any]] = {}
        self._segment_news: dict[str, dict[str, Any]] = {}
        self._segment_events: dict[str, list[dict[str, Any]]] = {}
        self._segment_chokepoint: dict[str, dict[str, Any]] = {}
        self._transmission_by_key: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
        self._themes_by_stock = themes_by_stock
        self._segments_by_stock = segments_by_stock
        self._company_profiles = company_profiles
        self._lock = Lock()

    def theme_row(self, db: Session, stock_id: str) -> dict[str, Any]:
        if self._themes_by_stock is not None:
            row = self._themes_by_stock.get(str(stock_id))
            if row is not None:
                return row
            return {"name": "", "industry": "", "precise_group": "", "tags": []}
        return _theme_row(db, stock_id)

    def stock_segments(self, db: Session, stock_id: str) -> list[dict[str, Any]]:
        if self._segments_by_stock is not None:
            return list(self._segments_by_stock.get(str(stock_id), ()))
        return get_stock_segments(db, stock_id, ensure_schema=False)

    def company_profile(
        self,
        db: Session,
        stock_id: str,
        *,
        name: str = "",
        industry: str = "",
        precise_group: str = "",
    ) -> dict[str, Any]:
        if self._company_profiles is not None:
            cached = self._company_profiles.get(str(stock_id))
            if cached is not None:
                return cached
        return company_profile_for_stock(
            db,
            stock_id,
            name=name,
            industry=industry,
            precise_group=precise_group,
        )

    def segment_metric(self, db: Session, segment_id: str) -> dict[str, Any]:
        cached = self._segment_metric.get(segment_id)
        if cached is not None:
            return cached
        from backend.services.price_transmission import _latest_segment_metric

        with self._lock:
            cached = self._segment_metric.get(segment_id)
            if cached is not None:
                return cached
            cached = _latest_segment_metric(db, segment_id) if segment_id and segment_id != "unknown" else {}
            self._segment_metric[segment_id] = cached
            return cached

    def segment_news(self, db: Session, segment_id: str) -> dict[str, Any]:
        cached = self._segment_news.get(segment_id)
        if cached is not None:
            return cached
        from backend.services.price_transmission import _latest_segment_news

        with self._lock:
            cached = self._segment_news.get(segment_id)
            if cached is not None:
                return cached
            cached = (
                _latest_segment_news(db, segment_id)
                if segment_id and segment_id != "unknown"
                else {"hit_count": 0, "headlines": []}
            )
            self._segment_news[segment_id] = cached
            return cached

    def segment_events(self, db: Session, segment_id: str, *, limit: int = 8) -> list[dict[str, Any]]:
        cached = self._segment_events.get(segment_id)
        if cached is None:
            with self._lock:
                cached = self._segment_events.get(segment_id)
                if cached is None:
                    cached = (
                        latest_industry_events(db, segment_id, limit=8, ensure_schema=False)
                        if segment_id and segment_id != "unknown"
                        else []
                    )
                    self._segment_events[segment_id] = cached
        return cached[: max(1, int(limit))]

    def segment_chokepoint(self, db: Session, segment_id: str) -> dict[str, Any]:
        cached = self._segment_chokepoint.get(segment_id)
        if cached is not None:
            return cached
        from backend.services.price_transmission import _compute_segment_chokepoint_uncached

        with self._lock:
            cached = self._segment_chokepoint.get(segment_id)
            if cached is not None:
                return cached
            # Release lock? No: all helpers below acquire self._lock only if uncached.
            # Pre-populate metric/events before calling uncached to avoid nested lock re-entry.
            metric_needed = segment_id not in self._segment_metric
            events_needed = segment_id not in self._segment_events
        if metric_needed:
            self.segment_metric(db, segment_id)
        if events_needed:
            self.segment_events(db, segment_id, limit=8)
        with self._lock:
            cached = self._segment_chokepoint.get(segment_id)
            if cached is not None:
                return cached
            cached = _compute_segment_chokepoint_uncached(
                db,
                segment_id,
                assume_schema_ready=True,
                segment_data_cache=self,
            )
            self._segment_chokepoint[segment_id] = cached
            return cached

    def transmission_for_primary(
        self,
        db: Session,
        primary_id: str,
        pricing_power: str,
        pricing_level: str,
    ) -> list[dict[str, Any]]:
        key = (primary_id, pricing_power, pricing_level)
        cached = self._transmission_by_key.get(key)
        if cached is not None:
            return cached
        from backend.services.price_transmission import _compute_transmission_for_primary

        # Compute outside lock so nested metric/news/events lookups can acquire _lock safely.
        computed = _compute_transmission_for_primary(
            db,
            primary_id,
            pricing_power,
            pricing_level,
            assume_schema_ready=True,
            segment_data_cache=self,
        )
        with self._lock:
            self._transmission_by_key[key] = computed
            return computed

    def segment_common(self, db: Session, segment_id: str) -> dict[str, Any]:
        cached = self._segment_common.get(segment_id)
        if cached is not None:
            return cached
        # Keep the first load serialized.  There are only 83 segments, while
        # avoiding duplicate first-use queries makes worker output deterministic.
        with self._lock:
            cached = self._segment_common.get(segment_id)
            if cached is not None:
                return cached
            metrics = (
                latest_segment_observation(
                    db,
                    segment_id,
                    ensure_schema=False,
                )
                if segment_id and segment_id != "unknown"
                else {}
            )
            events = (
                latest_industry_events(
                    db,
                    segment_id,
                    limit=4,
                    ensure_schema=False,
                )
                if segment_id and segment_id != "unknown"
                else []
            )
            cached = {
                # Fetch one spare row so excluding the current stock still
                # preserves the historical 12-peer contract.
                "peers": get_segment_stocks(
                    db,
                    [segment_id] if segment_id else [],
                    curated_only=True,
                    limit=13,
                    ensure_schema=False,
                ),
                "global_leaders": _latest_leaders(
                    db,
                    [segment_id] if segment_id else [],
                    ensure_schema=False,
                ),
                "metrics": metrics,
                "events": events,
            }
            self._segment_common[segment_id] = cached
            return cached


def prepare_supply_chain_export_cache(db: Session) -> SupplyChainExportCache:
    """Prepare mutable schemas and preload market-wide metadata once before export."""
    from backend.services.company_profile import load_company_profile_cache

    ensure_stock_segment_map_table(db)
    ensure_transmission_tables(db)
    ensure_global_indicator_kline_table(db)

    themes_by_stock: dict[str, dict[str, Any]] = {}
    try:
        for row in db.execute(text("SELECT stock_id, name, industry FROM stock_basic")).fetchall():
            sid = str(row[0] or "")
            if sid:
                themes_by_stock[sid] = {
                    "name": str(row[1] or ""),
                    "industry": str(row[2] or ""),
                    "precise_group": str(row[2] or ""),
                    "tags": [],
                }
        for row in db.execute(
            text("SELECT stock_id, name, industry, precise_group, hot_tags FROM stock_theme_cache")
        ).fetchall():
            sid = str(row[0] or "")
            if not sid:
                continue
            try:
                tags = json.loads(row[4] or "[]")
            except Exception:
                tags = []
            themes_by_stock[sid] = {
                "name": str(row[1] or ""),
                "industry": str(row[2] or ""),
                "precise_group": str(row[3] or ""),
                "tags": tags if isinstance(tags, list) else [],
            }
    except Exception:
        db.rollback()
        themes_by_stock = None  # type: ignore[assignment]

    seg_map = segment_by_id()
    segments_by_stock: dict[str, list[dict[str, Any]]] = {}
    try:
        seg_rows = db.execute(
            text(
                """
                SELECT stock_id, segment_id, is_primary, source, product_role,
                       confidence, review_status, sources_json
                FROM stock_segment_map
                ORDER BY stock_id, is_primary DESC, segment_id
                """
            )
        ).fetchall()
        for stock_id, segment_id, is_primary, source, product_role, confidence, review_status, sources_json in seg_rows:
            seg = seg_map.get(str(segment_id or ""), {})
            try:
                sources = json.loads(sources_json or "[]")
            except Exception:
                sources = []
            segments_by_stock.setdefault(str(stock_id), []).append(
                {
                    "id": str(segment_id),
                    "name": str(seg.get("name") or segment_id),
                    "is_primary": bool(is_primary),
                    "stage": str(seg.get("stage") or ""),
                    "pricing_power": str(seg.get("pricing_power") or ""),
                    "pricing_power_level": str(seg.get("pricing_power_level") or "medium"),
                    "pricing_logic": str(seg.get("pricing_logic") or ""),
                    "source": str(source or ""),
                    "product_role": str(product_role or ""),
                    "confidence": float(confidence or 0),
                    "review_status": str(review_status or ""),
                    "sources": sources if isinstance(sources, list) else [],
                }
            )
    except Exception:
        db.rollback()
        segments_by_stock = None  # type: ignore[assignment]

    try:
        company_profiles = load_company_profile_cache(db)
    except Exception:
        db.rollback()
        company_profiles = None

    return SupplyChainExportCache(
        themes_by_stock=themes_by_stock,
        segments_by_stock=segments_by_stock,
        company_profiles=company_profiles,
    )


def _build_segment_view(
    db: Session,
    stock_id: str,
    segment: dict[str, Any],
    *,
    export_cache: SupplyChainExportCache | None = None,
) -> dict[str, Any]:
    """Upstream/downstream names + peer stocks for one selected segment only."""
    seg_map = segment_by_id()
    seg_id = str(segment.get("id") or "")
    meta = seg_map.get(seg_id, {})
    upstream_ids = list(dict.fromkeys(meta.get("upstream") or []))
    downstream_ids = list(dict.fromkeys(meta.get("downstream") or []))
    common = export_cache.segment_common(db, seg_id) if export_cache is not None else None
    peers = (
        [row for row in common["peers"] if str(row.get("stock_id") or "") != stock_id][:12]
        if common is not None
        else get_segment_stocks(
            db,
            [seg_id] if seg_id else [],
            exclude_stock_id=stock_id,
            curated_only=True,
            limit=12,
        )
    )
    return {
        "segment_id": seg_id,
        "stage": segment.get("stage") or meta.get("stage") or "待觀察",
        "position": segment.get("name") or meta.get("name") or "",
        "pricing_power": segment.get("pricing_power") or meta.get("pricing_power") or "待觀察",
        "pricing_power_level": segment.get("pricing_power_level") or meta.get("pricing_power_level") or "medium",
        "pricing_logic": segment.get("pricing_logic") or meta.get("pricing_logic") or "",
        "upstream": {
            "segments": _segment_groups(upstream_ids),
            # Intentionally empty: Taiwan stock links are peers-only in the UI.
            "stocks": [],
        },
        "peers": {
            "segments": _segment_groups([seg_id] if seg_id else []),
            "stocks": peers,
        },
        "downstream": {
            "segments": _segment_groups(downstream_ids),
            "stocks": [],
        },
        "global_leaders": common["global_leaders"] if common is not None else _latest_leaders(db, [seg_id] if seg_id else []),
        "metrics": common["metrics"] if common is not None else (latest_segment_observation(db, seg_id) if seg_id and seg_id != "unknown" else {}),
        "events": common["events"] if common is not None else (latest_industry_events(db, seg_id, limit=4) if seg_id and seg_id != "unknown" else []),
    }


def supply_chain_snapshot(
    db: Session,
    stock_id: str,
    *,
    export_cache: SupplyChainExportCache | None = None,
) -> dict[str, Any]:
    theme = export_cache.theme_row(db, stock_id) if export_cache is not None else _theme_row(db, stock_id)
    raw_segments = (
        export_cache.stock_segments(db, stock_id)
        if export_cache is not None
        else get_stock_segments(db, stock_id, ensure_schema=True)
    )
    segments = list(raw_segments)
    seg_map = segment_by_id()

    if not segments:
        fallback_group = theme.get("precise_group") or theme.get("industry") or "未知"
        segments = [
            {
                "id": "unknown",
                "name": fallback_group,
                "is_primary": True,
                "stage": "待觀察",
                "pricing_power": "待觀察",
                "pricing_logic": "尚無 curated 產業標籤，待排程重建主題後再比對。",
                "source": "fallback",
            }
        ]

    formal_segments = [segment for segment in segments if not segment_membership_is_display_only(segment)]
    primary = next((segment for segment in formal_segments if segment.get("is_primary")), None)
    if primary is None and formal_segments:
        primary = formal_segments[0]
    if primary is None:
        # Keep display-only candidates selectable, but never let their ordering
        # become the stock's active production classification.
        fallback_group = theme.get("precise_group") or theme.get("industry") or "未知"
        primary = {
            "id": "unknown",
            "name": fallback_group,
            "is_primary": True,
            "stage": "待觀察",
            "pricing_power": "待觀察",
            "pricing_logic": "外部候選分類尚未取得第一方證據，不套用正式產業訊號。",
            "source": "fallback",
        }
        segments = [primary, *segments]
    primary_id = str(primary.get("id") or "")

    views: dict[str, Any] = {}
    for seg in segments:
        sid = str(seg.get("id") or "")
        if not sid:
            continue
        view = _build_segment_view(
            db,
            stock_id,
            seg,
            export_cache=export_cache,
        )
        if segment_membership_is_display_only(seg):
            view.update(
                {
                    "reference_only": True,
                    "signal_eligible": False,
                    "pricing_power": "待覆核",
                    "pricing_power_level": "medium",
                    "pricing_logic": "此為外部候選分類，只供產業位置參考；未套用族群訊號、事件或海外龍頭。",
                    "global_leaders": [],
                    "metrics": {},
                    "events": [],
                }
            )
        else:
            view["signal_eligible"] = True
        views[sid] = view

    active = views.get(primary_id) or next(iter(views.values()), {})
    # Hot tags that merely repeat segment names are omitted; segments are selectable.
    segment_names = {str(s.get("name") or "") for s in segments}
    tags = [
        tag
        for tag in (theme.get("tags") or [])
        if tag and tag not in segment_names
    ][:8]

    if export_cache is not None:
        transmission, chokepoint = transmission_for_stock(
            db,
            stock_id,
            assume_schema_ready=True,
            segments=raw_segments,
            segment_data_cache=export_cache,
        )
    else:
        transmission, chokepoint = transmission_for_stock(
            db,
            stock_id,
            assume_schema_ready=False,
        )
    path_ids = (
        (relation_paths_to(primary_id, max_hops=2) or [[primary_id]])[0]
        if primary_id and primary_id != "unknown"
        else []
    )
    primary_topic_id = str(((seg_map.get(primary_id, {}).get("topic_ids") or [""])[0]))
    company = (
        export_cache.company_profile(
            db,
            stock_id,
            name=theme.get("name") or "",
            industry=theme.get("industry") or "",
            precise_group=primary.get("name") or theme.get("precise_group") or "",
        )
        if export_cache is not None
        else company_profile_for_stock(
            db,
            stock_id,
            name=theme.get("name") or "",
            industry=theme.get("industry") or "",
            precise_group=primary.get("name") or theme.get("precise_group") or "",
        )
    )
    active_path = [
        {"id": sid, "name": str(seg_map.get(sid, {}).get("name") or sid)}
        for sid in path_ids
        if sid
    ]

    return {
        "stock_id": stock_id,
        "name": theme["name"],
        "company_profile": company.get("profile") or {},
        "themes": company.get("themes") or [],
        "profile_source_status": company.get("source_status") or "taxonomy_fallback",
        "industry": theme["industry"],
        "precise_group": primary.get("name") or theme.get("precise_group") or "",
        "segments": segments,
        "primary_segment": primary,
        "active_segment_id": primary_id,
        "external_reference_candidate_count": sum(
            1 for segment in segments if segment_membership_is_display_only(segment)
        ),
        "views": views,
        "stage": active.get("stage") or "待觀察",
        "position": active.get("position") or "",
        "tags": tags,
        "pricing_power": active.get("pricing_power") or "待觀察",
        "pricing_power_level": active.get("pricing_power_level") or "medium",
        "pricing_logic": active.get("pricing_logic") or "",
        "upstream": active.get("upstream") or {"segments": [], "stocks": []},
        "peers": active.get("peers") or {"segments": [], "stocks": []},
        "downstream": active.get("downstream") or {"segments": [], "stocks": []},
        "global_leaders": active.get("global_leaders") or [],
        "transmission": transmission,
        "chokepoint": chokepoint,
        "active_path": active_path,
        "map_link": f"/industry-map?topic={primary_topic_id}&segment={primary_id}&stock_id={stock_id}",
        "method_note": "可切換該公司的產業環節；外部候選只供分類參考，不套用族群訊號、價格傳導或咽喉分數。正式環節的台股連結只列同業，海外龍頭附業務角色。",
    }
