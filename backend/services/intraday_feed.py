"""Free live/delayed intraday market feed service mirroring Cloudflare Pages _worker.js.

Strictly isolated from post-close SQLite storage and strategy calculations:
- Never writes to chip_strategy.db or mutates any post-close tables.
- Mirrors the exact four /intraday/* endpoints exposed by frontend/public/_worker.js:
  1. /intraday/quotes       (TWSE/TPEx MIS + fail-soft Yahoo Finance v8 fallback for <= 8 symbols)
  2. /intraday/chart        (Yahoo Finance v8 5m 1d bars + cumulative VWAP)
  3. /intraday/market-board (Fail-soft TWSE STOCK_DAY_ALL + MI_INDEX + TPEx OpenAPI)
  4. /intraday/tpex-board   (Legacy TPEx-only schema parity)
"""

from __future__ import annotations

from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import json
import math
import re
import threading
import time
from typing import Any, Callable
from urllib.parse import quote

import requests

TPEX_SOURCE = "TPEx OpenAPI"
TPEX_SOURCE_URL = "https://www.tpex.org.tw/openapi/"
TWSE_OPENAPI_URL = "https://openapi.twse.com.tw/"
MIS_SOURCE = "TWSE/TPEx MIS"
MIS_SOURCE_URL = "https://mis.twse.com.tw/stock/index.jsp"
YAHOO_SOURCE = "Yahoo Finance"

TPEX_ENDPOINTS = {
    "gainers": "https://www.tpex.org.tw/openapi/v1/tpex_active_advanced",
    "decliners": "https://www.tpex.org.tw/openapi/v1/tpex_active_declined",
    "active": "https://www.tpex.org.tw/openapi/v1/tpex_active_dollar_volume",
}

TWSE_ENDPOINTS = {
    "dailyAll": "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL",
    "miIndex": "https://openapi.twse.com.tw/v1/exchangeReport/MI_INDEX",
}

SECTOR_WHITELIST = (
    "半導體類指數",
    "電子工業類指數",
    "電腦及週邊設備類指數",
    "電子零組件類指數",
    "通信網路類指數",
    "光電類指數",
    "其他電子類指數",
    "電子通路類指數",
    "電機機械類指數",
    "航運類指數",
    "金融保險類指數",
    "生技醫療類指數",
    "建材營造類指數",
    "資訊服務類指數",
    "鋼鐵類指數",
    "綠能環保類指數",
)
_SECTOR_SET = frozenset(SECTOR_WHITELIST)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

FETCH_TIMEOUT_SECONDS = 5.0
MARKET_FETCH_TIMEOUT_SECONDS = 8.0
MAX_TPEX_RESPONSE_BYTES = 128_000
MAX_TWSE_RESPONSE_BYTES = 2_500_000
MAX_QUOTES_RESPONSE_BYTES = 512_000
MAX_CHART_RESPONSE_BYTES = 512_000
MAX_SOURCE_AGE_DAYS = 14
MAX_QUOTE_SYMBOLS = 40

TAIPEI_TZ = timezone(timedelta(hours=8))

_SYMBOL_KEY_RE = re.compile(r"^(?:(tse)_(t00)|(otc)_(o00)|(tse|otc)_([0-9]{4,6}[A-Za-z]?))\Z")
_FOUR_DIGIT_RE = re.compile(r"^\d{4}\Z")
_EIGHT_DIGIT_RE = re.compile(r"^\d{8}\Z")
_TIME_HMS_RE = re.compile(r"^\d{2}:\d{2}:\d{2}\Z")
_NUM_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?\Z")
_PCT_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?%?\Z")
_CTRL_RE = re.compile(r"[\x00-\x1f]")
_JSON_CT_RE = re.compile(r"^application/json(?:\s*;|$)", re.IGNORECASE)


class IntradayFeedError(Exception):
    """Structured error mapped to HTTP status codes for /intraday/* routes."""

    def __init__(self, code: str, status: int = 502):
        super().__init__(code)
        self.code = code
        self.status = status


class _TTLCache:
    """Small thread-safe bounded LRU-TTL cache for local FastAPI development."""

    def __init__(self, max_entries: int = 128):
        self._max_entries = max_entries
        self._lock = threading.Lock()
        self._entries: OrderedDict[str, tuple[float, Any, str]] = OrderedDict()

    def get(self, key: str) -> tuple[Any, str] | None:
        now_mono = time.monotonic()
        with self._lock:
            item = self._entries.get(key)
            if item is None:
                return None
            expires_at, payload, cache_control = item
            if now_mono >= expires_at:
                self._entries.pop(key, None)
                return None
            self._entries.move_to_end(key)
            return payload, cache_control

    def set(self, key: str, payload: Any, ttl_seconds: int, cache_control: str) -> None:
        if ttl_seconds <= 0:
            return
        expires_at = time.monotonic() + ttl_seconds
        with self._lock:
            self._entries[key] = (expires_at, payload, cache_control)
            self._entries.move_to_end(key)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


_CACHE = _TTLCache(max_entries=128)


def clear_intraday_cache() -> None:
    """Clear in-memory intraday feed cache (used in tests and manual resets)."""
    _CACHE.clear()


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _taipei_date(now: datetime) -> str:
    return now.astimezone(TAIPEI_TZ).strftime("%Y-%m-%d")


def is_taipei_trading_window(now: datetime) -> bool:
    tpe = now.astimezone(TAIPEI_TZ)
    if tpe.weekday() >= 5:  # Sat=5, Sun=6
        return False
    clock = tpe.hour * 60 + tpe.minute
    return (8 * 60 + 45) <= clock <= (13 * 60 + 40)


def _date_from_source(value: Any, today_iso: str) -> str:
    if not isinstance(value, str) or not _EIGHT_DIGIT_RE.match(value):
        raise IntradayFeedError("invalid_source_date")
    iso = f"{value[:4]}-{value[4:6]}-{value[6:8]}"
    try:
        parsed = datetime.strptime(iso, "%Y-%m-%d").date()
        today = datetime.strptime(today_iso, "%Y-%m-%d").date()
    except ValueError as exc:
        raise IntradayFeedError("invalid_source_date") from exc
    if parsed > today or (today - parsed).days > MAX_SOURCE_AGE_DAYS:
        raise IntradayFeedError("invalid_source_date")
    return iso


def _roc_date_to_iso(value: Any) -> str | None:
    digits = re.sub(r"[^0-9]", "", str(value or "").strip())
    if len(digits) == 7:
        year = int(digits[:3]) + 1911
        iso = f"{year:04d}-{digits[3:5]}-{digits[5:7]}"
    elif len(digits) == 8:
        iso = f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}"
    else:
        return None
    try:
        datetime.strptime(iso, "%Y-%m-%d")
        return iso
    except ValueError:
        return None


def _numeric(value: Any, *, positive: bool = False, nonnegative: bool = False, percent: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise IntradayFeedError("invalid_source_row")
    normalized = str(value).strip().replace(",", "")
    pattern = _PCT_RE if percent else _NUM_RE
    if not pattern.match(normalized):
        raise IntradayFeedError("invalid_source_row")
    raw_num = normalized[:-1] if percent and normalized.endswith("%") else normalized
    result = float(raw_num)
    if (
        not math.isfinite(result)
        or abs(math.trunc(result)) > 9_007_199_254_740_991
        or (positive and result <= 0)
        or (nonnegative and result < 0)
    ):
        raise IntradayFeedError("invalid_source_row")
    return int(result) if result.is_integer() else result


def _soft_number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip().replace(",", "").rstrip("%")
    if not text or text in {"-", "--"} or text.startswith("X"):
        return None
    try:
        num = float(text)
    except ValueError:
        return None
    return num if math.isfinite(num) else None


def _round_half_away(value: float, ndigits: int = 0) -> float | int:
    """Match JS Math.round(x * 10^d) / 10^d rounding semantics closely."""
    scale = 10**ndigits
    rounded = math.floor(value * scale + 0.5) if value >= 0 else math.ceil(value * scale - 0.5)
    if ndigits == 0:
        return int(rounded)
    return rounded / scale


def _parse_modified_header(value: str | None, now: datetime) -> str | None:
    if not value:
        return None
    try:
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    if parsed > now + timedelta(seconds=120):
        return None
    return _iso_utc(parsed)


# Fetcher signature: (url, headers, timeout, max_bytes) -> (payload, response_headers_dict)
FetcherFn = Callable[[str, dict[str, str], float, int], tuple[Any, dict[str, str]]]


def _default_fetch_json(
    url: str,
    headers: dict[str, str],
    timeout: float,
    max_bytes: int,
) -> tuple[Any, dict[str, str]]:
    req_headers = {"Accept": "application/json", **headers}
    try:
        with requests.get(
            url,
            headers=req_headers,
            timeout=timeout,
            allow_redirects=False,
            stream=True,
        ) as resp:
            if resp.status_code != 200:
                raise IntradayFeedError("upstream_unavailable", 503)
            content_type = resp.headers.get("Content-Type", "")
            if not _JSON_CT_RE.match(content_type):
                raise IntradayFeedError("invalid_source_response", 502)
            declared = resp.headers.get("Content-Length")
            if declared is not None:
                try:
                    if int(declared) > max_bytes:
                        raise IntradayFeedError("invalid_source_response", 502)
                except ValueError:
                    pass
            chunks: list[bytes] = []
            total = 0
            for chunk in resp.iter_content(chunk_size=16_384):
                if not chunk:
                    continue
                total += len(chunk)
                if total > max_bytes:
                    raise IntradayFeedError("invalid_source_response", 502)
                chunks.append(chunk)
            raw_bytes = b"".join(chunks)
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
    except IntradayFeedError:
        raise
    except requests.Timeout as exc:
        raise IntradayFeedError("upstream_timeout", 504) from exc
    except requests.RequestException as exc:
        raise IntradayFeedError("upstream_unavailable", 503) from exc

    try:
        payload = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise IntradayFeedError("invalid_source_response", 502) from exc
    return payload, resp_headers


def _normalize_symbol_key(raw: str) -> str | None:
    match = _SYMBOL_KEY_RE.match(raw)
    if not match:
        return None
    if match.group(1) and match.group(2):
        return "tse_t00"
    if match.group(3) and match.group(4):
        return "otc_o00"
    ex = match.group(5).lower()
    code = match.group(6).upper()
    return f"{ex}_{code}"


def parse_requested_symbols(raw_param: str | None) -> list[str]:
    if not raw_param:
        return []
    seen: set[str] = set()
    result: list[str] = []
    for token in str(raw_param).split(","):
        raw = token.strip()
        if not raw:
            continue
        normalized = _normalize_symbol_key(raw)
        if not normalized:
            raise IntradayFeedError("invalid_symbol", 400)
        if normalized not in seen:
            seen.add(normalized)
            result.append(normalized)
            if len(result) > MAX_QUOTE_SYMBOLS:
                raise IntradayFeedError("too_many_symbols", 400)
    return sorted(result)


def symbol_key_to_yahoo(key: str) -> str | None:
    ex, code = key.split("_", 1)
    if code == "t00":
        return "^TWII"
    if code == "o00":
        return None
    return f"{code}.TW" if ex == "tse" else f"{code}.TWO"


def _parse_order_book_levels(prices_raw: Any, lots_raw: Any) -> list[dict[str, Any]]:
    if not prices_raw or not lots_raw:
        return []
    prices = str(prices_raw).split("_")
    lots = str(lots_raw).split("_")
    levels: list[dict[str, Any]] = []
    for price_str, lot_str in zip(prices[:5], lots[:5]):
        price = _soft_number(price_str)
        lot_count = _soft_number(lot_str)
        if price is not None and price > 0 and lot_count is not None and lot_count >= 0:
            levels.append({"price": price, "lots": int(_round_half_away(lot_count))})
    return levels


def normalize_mis_quote(item: Any) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    ex = str(item.get("ex") or "").strip().lower()
    code = str(item.get("c") or "").strip()
    if ex not in ("tse", "otc") or not code:
        return None
    key = f"{ex}_{code}"
    is_index = code in ("t00", "o00")
    prev_close = _soft_number(item.get("y"))
    trade_price = _soft_number(item.get("z"))
    open_price = _soft_number(item.get("o"))
    high = _soft_number(item.get("h"))
    low = _soft_number(item.get("l"))
    limit_up = _soft_number(item.get("u"))
    limit_down = _soft_number(item.get("w"))
    volume_lots = _soft_number(item.get("v"))
    last_trade_lots = _soft_number(item.get("tv"))

    bids = [] if is_index else _parse_order_book_levels(item.get("b"), item.get("g"))
    asks = [] if is_index else _parse_order_book_levels(item.get("a"), item.get("f"))
    bid_total_lots = sum(lvl["lots"] for lvl in bids)
    ask_total_lots = sum(lvl["lots"] for lvl in asks)
    book_total = bid_total_lots + ask_total_lots
    bid_ratio_pct = round((bid_total_lots / book_total) * 100.0, 1) if book_total > 0 else None

    price = trade_price if trade_price is not None and trade_price > 0 else None
    price_source = "trade" if price is not None else "unavailable"
    indicative_price: float | None = None
    if price is None:
        best_bid = bids[0]["price"] if bids else None
        best_ask = asks[0]["price"] if asks else None
        if best_bid is not None and best_ask is not None:
            indicative_price = round((best_bid + best_ask) / 2.0, 2)
            price_source = "bid_ask_midpoint"
        elif best_bid is not None or best_ask is not None:
            indicative_price = best_bid if best_bid is not None else best_ask
            price_source = "bid_ask_indicative"

    ref_price = price if price is not None else indicative_price
    change = (
        round(ref_price - prev_close, 4)
        if ref_price is not None and prev_close is not None and prev_close > 0
        else None
    )
    change_pct = (
        round((change / prev_close) * 100.0, 2)
        if change is not None and prev_close is not None and prev_close > 0
        else None
    )

    limit_state: str | None = None
    if not is_index and price is not None:
        if limit_up is not None and limit_up > 0 and price >= limit_up - 1e-6:
            limit_state = "limit_up"
        elif limit_down is not None and limit_down > 0 and price <= limit_down + 1e-6:
            limit_state = "limit_down"

    raw_time = item.get("t")
    trade_time = raw_time.strip() if isinstance(raw_time, str) and _TIME_HMS_RE.match(raw_time.strip()) else None

    return {
        "key": key,
        "stock_id": code,
        "name": str(item.get("n") or item.get("nf") or code).strip(),
        "market": "twse" if ex == "tse" else "tpex",
        "is_index": is_index,
        "price": price,
        "indicative_price": indicative_price,
        "price_source": price_source,
        "prev_close": prev_close,
        "open": open_price if open_price is not None and open_price > 0 else None,
        "high": high if high is not None and high > 0 else None,
        "low": low if low is not None and low > 0 else None,
        "limit_up": limit_up if (not is_index and limit_up is not None and limit_up > 0) else None,
        "limit_down": limit_down if (not is_index and limit_down is not None and limit_down > 0) else None,
        "limit_state": limit_state,
        "change": change,
        "change_pct": change_pct,
        "volume_lots": int(_round_half_away(volume_lots)) if volume_lots is not None and volume_lots >= 0 else None,
        "last_trade_lots": (
            int(_round_half_away(last_trade_lots)) if last_trade_lots is not None and last_trade_lots >= 0 else None
        ),
        "trade_date": _roc_date_to_iso(item.get("d")),
        "trade_time": trade_time,
        "bids": bids,
        "asks": asks,
        "bid_total_lots": bid_total_lots,
        "ask_total_lots": ask_total_lots,
        "bid_ratio_pct": bid_ratio_pct,
    }


def _fetch_yahoo_chart(key: str, fetcher: FetcherFn) -> dict[str, Any]:
    yahoo_sym = symbol_key_to_yahoo(key)
    if not yahoo_sym:
        raise IntradayFeedError("unsupported_chart_symbol", 400)
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{quote(yahoo_sym, safe='')}?interval=5m&range=1d"
    payload, _ = fetcher(
        url,
        {"User-Agent": USER_AGENT},
        MARKET_FETCH_TIMEOUT_SECONDS,
        MAX_CHART_RESPONSE_BYTES,
    )
    results = (payload.get("chart") or {}).get("result") if isinstance(payload, dict) else None
    result = results[0] if isinstance(results, list) and results else None
    if not isinstance(result, dict) or not isinstance(result.get("meta"), dict):
        raise IntradayFeedError("invalid_source_response", 502)

    meta = result["meta"]
    timestamps = result.get("timestamp") if isinstance(result.get("timestamp"), list) else []
    quotes_list = (result.get("indicators") or {}).get("quote") or []
    quote_obj = quotes_list[0] if isinstance(quotes_list, list) and quotes_list and isinstance(quotes_list[0], dict) else {}
    opens = quote_obj.get("open") or []
    highs = quote_obj.get("high") or []
    lows = quote_obj.get("low") or []
    closes = quote_obj.get("close") or []
    volumes = quote_obj.get("volume") or []

    points: list[dict[str, Any]] = []
    pv_sum = 0.0
    vol_sum = 0.0
    for idx, raw_ts in enumerate(timestamps):
        ts = _soft_number(raw_ts)
        close = _soft_number(closes[idx]) if idx < len(closes) else None
        if ts is None or ts <= 0 or close is None or close <= 0:
            continue
        ts_int = int(ts)
        open_v = (_soft_number(opens[idx]) if idx < len(opens) else None) or close
        high_v = (_soft_number(highs[idx]) if idx < len(highs) else None) or close
        low_v = (_soft_number(lows[idx]) if idx < len(lows) else None) or close
        vol_shares = max(0.0, (_soft_number(volumes[idx]) if idx < len(volumes) else None) or 0.0)
        vol_lots = int(_round_half_away(vol_shares / 1000.0))
        if vol_shares > 0:
            pv_sum += close * vol_shares
            vol_sum += vol_shares
        try:
            tpe_dt = datetime.fromtimestamp(ts_int, tz=TAIPEI_TZ)
        except (OverflowError, OSError, ValueError):
            continue
        points.append(
            {
                "time": ts_int,
                "label": tpe_dt.strftime("%H:%M"),
                "open": round(open_v, 2),
                "high": round(high_v, 2),
                "low": round(low_v, 2),
                "close": round(close, 2),
                "volume_lots": vol_lots,
            }
        )

    reg_time = _soft_number(meta.get("regularMarketTime"))
    reg_time_int: int | None = None
    market_time: str | None = None
    if reg_time is not None and reg_time > 0:
        try:
            reg_time_int = int(reg_time)
            market_time = _iso_utc(datetime.fromtimestamp(reg_time_int, tz=timezone.utc))
        except (OverflowError, OSError, ValueError):
            reg_time_int = None
            market_time = None
    last_ts = points[-1]["time"] if points else reg_time_int
    as_of: str | None = None
    if last_ts:
        try:
            as_of = datetime.fromtimestamp(last_ts, tz=TAIPEI_TZ).strftime("%Y-%m-%d")
        except (OverflowError, OSError, ValueError):
            as_of = None
    prev_close = _soft_number(meta.get("chartPreviousClose"))
    if prev_close is None:
        prev_close = _soft_number(meta.get("previousClose"))
    regular_price = _soft_number(meta.get("regularMarketPrice"))
    if regular_price is None and points:
        regular_price = points[-1]["close"]
    day_vol_shares = _soft_number(meta.get("regularMarketVolume"))
    vwap = round(pv_sum / vol_sum, 2) if vol_sum > 0 else None

    return {
        "source": YAHOO_SOURCE,
        "symbol": key,
        "yahoo_symbol": yahoo_sym,
        "as_of": as_of,
        "prev_close": prev_close,
        "price": regular_price,
        "day_high": _soft_number(meta.get("regularMarketDayHigh")),
        "day_low": _soft_number(meta.get("regularMarketDayLow")),
        "day_volume_lots": int(_round_half_away(day_vol_shares / 1000.0)) if day_vol_shares is not None else None,
        "market_time": market_time,
        "vwap": vwap,
        "points": points,
    }


def _parse_tpex_row(raw: Any, kind: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise IntradayFeedError("invalid_source_row")
    stock_id = str(raw.get("SecuritiesCompanyCode") or "").strip()
    name = str(raw.get("CompanyName") or "").strip()
    if not _FOUR_DIGIT_RE.match(stock_id) or not name or len(name) > 80 or _CTRL_RE.search(name):
        raise IntradayFeedError("invalid_source_row")
    row: dict[str, Any] = {
        "stock_id": stock_id,
        "name": name,
        "market": "tpex",
        "price": None,
        "change": None,
        "change_pct": None,
        "volume_lots": None,
        "trade_amount": None,
    }
    if kind == "active":
        row["volume_lots"] = _numeric(raw.get("NumberOfThousandSharesTraded"), positive=True)
        row["trade_amount"] = _numeric(raw.get("TradeAmount"), positive=True)
    else:
        row["price"] = _numeric(raw.get("ClosingPrice"), positive=True)
        row["change"] = _numeric(raw.get("Up") if kind == "gainers" else raw.get("Down"))
        row["change_pct"] = _numeric(
            raw.get("UpRatio") if kind == "gainers" else raw.get("DownRatio"),
            percent=True,
        )
        if (kind == "gainers" and (row["change"] < 0 or row["change_pct"] < 0)) or (
            kind == "decliners" and (row["change"] > 0 or row["change_pct"] > 0)
        ):
            raise IntradayFeedError("invalid_source_row")
    return row


def _fetch_tpex_board_kind(kind: str, today: str, fetcher: FetcherFn, now: datetime) -> dict[str, Any]:
    raw_rows, headers = fetcher(
        TPEX_ENDPOINTS[kind],
        {"User-Agent": USER_AGENT},
        FETCH_TIMEOUT_SECONDS,
        MAX_TPEX_RESPONSE_BYTES,
    )
    if not isinstance(raw_rows, list) or len(raw_rows) < 1 or len(raw_rows) > 100:
        raise IntradayFeedError("invalid_source_response")
    dates = {_date_from_source(row.get("Date") if isinstance(row, dict) else None, today) for row in raw_rows}
    if len(dates) != 1:
        raise IntradayFeedError("mixed_source_dates")
    rows = [_parse_tpex_row(row, kind) for row in raw_rows]
    if len({row["stock_id"] for row in rows}) != len(rows):
        raise IntradayFeedError("duplicate_source_rows")
    metric = "trade_amount" if kind == "active" else "change_pct"
    if kind == "decliners":
        rows.sort(key=lambda r: (r[metric], r["stock_id"]))
    else:
        rows.sort(key=lambda r: (-r[metric], r["stock_id"]))
    return {
        "as_of": next(iter(dates)),
        "rows": rows,
        "modified_at": _parse_modified_header(headers.get("last-modified"), now),
    }


def _fetch_tpex_full(today: str, fetcher: FetcherFn, now: datetime) -> dict[str, Any]:
    with ThreadPoolExecutor(max_workers=3) as pool:
        f_gainers = pool.submit(_fetch_tpex_board_kind, "gainers", today, fetcher, now)
        f_decliners = pool.submit(_fetch_tpex_board_kind, "decliners", today, fetcher, now)
        f_active = pool.submit(_fetch_tpex_board_kind, "active", today, fetcher, now)
        gainers = f_gainers.result()
        decliners = f_decliners.result()
        active = f_active.result()

    if len({gainers["as_of"], decliners["as_of"], active["as_of"]}) != 1:
        raise IntradayFeedError("mixed_source_dates")

    modified = [gainers["modified_at"], decliners["modified_at"], active["modified_at"]]
    has_all_modified = all(modified)

    def _strip_market(row: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in row.items() if k != "market"}

    return {
        "as_of": gainers["as_of"],
        "source_modified_at": min(modified) if has_all_modified else None,
        "source_modified_at_latest": max(modified) if has_all_modified else None,
        "rankings": {
            "gainers": gainers["rows"],
            "decliners": decliners["rows"],
            "active": active["rows"],
        },
        "legacyRankings": {
            "gainers": [_strip_market(r) for r in gainers["rows"]],
            "decliners": [_strip_market(r) for r in decliners["rows"]],
            "active": [_strip_market(r) for r in active["rows"]],
        },
    }


def _fetch_twse_market_summary(fetcher: FetcherFn) -> dict[str, Any]:
    def _safe_mi_index() -> list[Any]:
        try:
            payload, _ = fetcher(
                TWSE_ENDPOINTS["miIndex"],
                {"User-Agent": USER_AGENT},
                MARKET_FETCH_TIMEOUT_SECONDS,
                512_000,
            )
            return payload if isinstance(payload, list) else []
        except Exception:
            return []

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_daily = pool.submit(
            fetcher,
            TWSE_ENDPOINTS["dailyAll"],
            {"User-Agent": USER_AGENT},
            MARKET_FETCH_TIMEOUT_SECONDS,
            MAX_TWSE_RESPONSE_BYTES,
        )
        f_index = pool.submit(_safe_mi_index)
        daily_payload, _ = f_daily.result()
        raw_indices = f_index.result()

    raw_stocks = daily_payload if isinstance(daily_payload, list) else []
    if not raw_stocks:
        raise IntradayFeedError("invalid_source_response")

    as_of: str | None = None
    advancers = 0
    decliners_count = 0
    unchanged = 0
    limit_up_count = 0
    limit_down_count = 0
    total_turnover_twd = 0.0
    equity_rows: list[dict[str, Any]] = []

    for raw in raw_stocks:
        if not isinstance(raw, dict):
            continue
        code = str(raw.get("Code") or "").strip()
        name = str(raw.get("Name") or "").strip()
        if as_of is None and raw.get("Date"):
            as_of = _roc_date_to_iso(raw.get("Date"))
        close = _soft_number(raw.get("ClosingPrice"))
        change = _soft_number(raw.get("Change"))
        volume_shares = _soft_number(raw.get("TradeVolume")) or 0.0
        value_twd = _soft_number(raw.get("TradeValue")) or 0.0
        if value_twd > 0:
            total_turnover_twd += value_twd

        if not _FOUR_DIGIT_RE.match(code) or not name or close is None or close <= 0:
            continue
        prev_close = close - change if change is not None else None
        change_pct = (
            round((change / prev_close) * 100.0, 2)
            if prev_close is not None and prev_close > 0 and change is not None
            else None
        )

        if change is not None:
            if change > 0:
                advancers += 1
            elif change < 0:
                decliners_count += 1
            else:
                unchanged += 1
        if change_pct is not None:
            if change_pct >= 9.5:
                limit_up_count += 1
            elif change_pct <= -9.5:
                limit_down_count += 1

        equity_rows.append(
            {
                "stock_id": code,
                "name": name,
                "market": "twse",
                "price": close,
                "change": change,
                "change_pct": change_pct,
                "volume_lots": int(_round_half_away(volume_shares / 1000.0)),
                "trade_amount_billion": round(value_twd / 1e8, 2),
                "trade_amount": int(_round_half_away(value_twd / 1000.0)),
            }
        )

    if not equity_rows:
        raise IntradayFeedError("invalid_source_response", 502)

    gainers = sorted(
        (r for r in equity_rows if r["change_pct"] is not None and r["change_pct"] > 0 and r["volume_lots"] >= 100),
        key=lambda r: (-r["change_pct"], -r["trade_amount_billion"], r["stock_id"]),
    )[:30]
    decliners = sorted(
        (r for r in equity_rows if r["change_pct"] is not None and r["change_pct"] < 0 and r["volume_lots"] >= 100),
        key=lambda r: (r["change_pct"], -r["trade_amount_billion"], r["stock_id"]),
    )[:30]
    active_value = sorted(
        (r for r in equity_rows if r["trade_amount_billion"] > 0),
        key=lambda r: (-r["trade_amount_billion"], r["stock_id"]),
    )[:30]
    active_volume = sorted(
        (r for r in equity_rows if r["volume_lots"] > 0),
        key=lambda r: (-r["volume_lots"], r["stock_id"]),
    )[:30]

    sectors: list[dict[str, Any]] = []
    for row in raw_indices:
        if not isinstance(row, dict):
            continue
        idx_name = str(row.get("指數") or "").strip()
        if idx_name not in _SECTOR_SET:
            continue
        close = _soft_number(row.get("收盤指數"))
        direction = str(row.get("漲跌") or "").strip()
        raw_change = _soft_number(row.get("漲跌點數"))
        signed_change = raw_change
        if signed_change is not None and direction == "-" and signed_change > 0:
            signed_change = -signed_change
        pct = _soft_number(row.get("漲跌百分比"))
        if pct is None and close is not None and signed_change is not None:
            prev = close - signed_change
            if prev > 0:
                pct = round((signed_change / prev) * 100.0, 2)
        elif pct is not None and direction == "-" and pct > 0:
            pct = -pct
        if close is not None and pct is not None:
            sectors.append(
                {
                    "name": re.sub(r"類指數$", "", idx_name),
                    "full_name": idx_name,
                    "close": close,
                    "change": signed_change,
                    "change_pct": pct,
                }
            )
    sectors.sort(key=lambda s: -s["change_pct"])

    return {
        "as_of": as_of,
        "breadth": {
            "total_equities": len(equity_rows),
            "advancers": advancers,
            "decliners": decliners_count,
            "unchanged": unchanged,
            "limit_up": limit_up_count,
            "limit_down": limit_down_count,
            "turnover_billion": round(total_turnover_twd / 1e8, 1),
        },
        "sectors": sectors,
        "rankings": {
            "gainers": gainers,
            "decliners": decliners,
            "active_value": active_value,
            "active_volume": active_volume,
        },
    }


def fetch_intraday_quotes(
    symbols_raw: str | None,
    *,
    fetcher: FetcherFn = _default_fetch_json,
    now_fn: Callable[[], datetime] = _utc_now,
    use_cache: bool = True,
) -> tuple[dict[str, Any], str]:
    symbols = parse_requested_symbols(symbols_raw)
    if not symbols:
        raise IntradayFeedError("missing_symbols", 400)

    canonical = ",".join(symbols)
    cache_key = f"quotes:{canonical}"
    if use_cache:
        hit = _CACHE.get(cache_key)
        if hit is not None:
            return hit

    checked_at = now_fn()
    in_session = is_taipei_trading_window(checked_at)
    ttl = 15 if in_session else 300
    cache_control = "public, max-age=10, s-maxage=15" if in_session else "public, max-age=60, s-maxage=300"

    ex_ch = "|".join(f"{sym}.tw" for sym in symbols)
    mis_url = f"https://mis.twse.com.tw/stock/api/getStockInfo.jsp?ex_ch={quote(ex_ch, safe='')}&json=1&delay=0"

    try:
        payload, _ = fetcher(
            mis_url,
            {
                "User-Agent": USER_AGENT,
                "Referer": "https://mis.twse.com.tw/stock/fibest.jsp",
            },
            MARKET_FETCH_TIMEOUT_SECONDS,
            MAX_QUOTES_RESPONSE_BYTES,
        )
        if not isinstance(payload, dict) or not isinstance(payload.get("msgArray"), list):
            raise IntradayFeedError("invalid_source_response", 502)
        quotes: dict[str, Any] = {}
        for raw in payload["msgArray"]:
            normalized = normalize_mis_quote(raw)
            if normalized is not None:
                quotes[normalized["key"]] = normalized
        quote_count = len(quotes)
        response_cache_control = cache_control if quote_count > 0 else "no-store"
        body = {
            "source": MIS_SOURCE,
            "source_url": MIS_SOURCE_URL,
            "fetched_at": _iso_utc(now_fn()),
            "in_session": in_session,
            "count": quote_count,
            "quotes": quotes,
        }
        if use_cache and quote_count > 0:
            _CACHE.set(cache_key, body, ttl, response_cache_control)
        return body, response_cache_control
    except Exception as exc:
        if len(symbols) <= 8:
            fallback_quotes: dict[str, Any] = {}

            def _fetch_one(key: str) -> tuple[str, dict[str, Any] | None]:
                if not symbol_key_to_yahoo(key):
                    return key, None
                try:
                    chart = _fetch_yahoo_chart(key, fetcher)
                    ex, code = key.split("_", 1)
                    prev = chart["prev_close"]
                    price = chart["price"]
                    change = round(price - prev, 4) if price is not None and prev is not None and prev > 0 else None
                    change_pct = (
                        round((change / prev) * 100.0, 2)
                        if change is not None and prev is not None and prev > 0
                        else None
                    )
                    pts = chart["points"]
                    return key, {
                        "key": key,
                        "stock_id": code,
                        "name": "發行量加權股價指數" if code == "t00" else code,
                        "market": "twse" if ex == "tse" else "tpex",
                        "is_index": code == "t00",
                        "price": price,
                        "indicative_price": None,
                        "price_source": "yahoo_fallback" if price is not None else "unavailable",
                        "prev_close": prev,
                        "open": pts[0]["open"] if pts else None,
                        "high": chart["day_high"],
                        "low": chart["day_low"],
                        "limit_up": None,
                        "limit_down": None,
                        "limit_state": None,
                        "change": change,
                        "change_pct": change_pct,
                        "volume_lots": chart["day_volume_lots"],
                        "last_trade_lots": None,
                        "trade_date": chart["as_of"],
                        "trade_time": f"{pts[-1]['label']}:00" if pts else None,
                        "bids": [],
                        "asks": [],
                        "bid_total_lots": 0,
                        "ask_total_lots": 0,
                        "bid_ratio_pct": None,
                    }
                except Exception:
                    return key, None

            with ThreadPoolExecutor(max_workers=min(4, len(symbols))) as pool:
                for key, item in pool.map(_fetch_one, symbols):
                    if item is not None:
                        fallback_quotes[key] = item

            if fallback_quotes:
                fb_cache = "public, max-age=30, s-maxage=60"
                body = {
                    "source": YAHOO_SOURCE,
                    "source_url": MIS_SOURCE_URL,
                    "fetched_at": _iso_utc(now_fn()),
                    "in_session": in_session,
                    "fallback": True,
                    "count": len(fallback_quotes),
                    "quotes": fallback_quotes,
                }
                if use_cache:
                    _CACHE.set(cache_key, body, 60, fb_cache)
                return body, fb_cache

        if isinstance(exc, IntradayFeedError):
            raise
        raise IntradayFeedError("upstream_unavailable", 503) from exc


def fetch_intraday_chart(
    symbol_raw: str | None,
    *,
    fetcher: FetcherFn = _default_fetch_json,
    now_fn: Callable[[], datetime] = _utc_now,
    use_cache: bool = True,
) -> tuple[dict[str, Any], str]:
    raw = str(symbol_raw or "").strip()
    symbol_key = _normalize_symbol_key(raw)
    if not symbol_key or symbol_key == "otc_o00":
        raise IntradayFeedError("invalid_symbol", 400)

    cache_key = f"chart:{symbol_key}"
    if use_cache:
        hit = _CACHE.get(cache_key)
        if hit is not None:
            return hit

    checked_at = now_fn()
    in_session = is_taipei_trading_window(checked_at)
    ttl = 60 if in_session else 600
    cache_control = "public, max-age=30, s-maxage=60" if in_session else "public, max-age=120, s-maxage=600"

    try:
        chart = _fetch_yahoo_chart(symbol_key, fetcher)
    except IntradayFeedError:
        raise
    except Exception as exc:
        raise IntradayFeedError("upstream_unavailable", 503) from exc
    body = {
        **chart,
        "fetched_at": _iso_utc(now_fn()),
        "in_session": in_session,
    }
    if use_cache:
        _CACHE.set(cache_key, body, ttl, cache_control)
    return body, cache_control


def fetch_intraday_market_board(
    *,
    fetcher: FetcherFn = _default_fetch_json,
    now_fn: Callable[[], datetime] = _utc_now,
    use_cache: bool = True,
) -> tuple[dict[str, Any], str]:
    cache_key = "market_board"
    if use_cache:
        hit = _CACHE.get(cache_key)
        if hit is not None:
            return hit

    checked_at = now_fn()
    today = _taipei_date(checked_at)

    twse: dict[str, Any] | None = None
    tpex: dict[str, Any] | None = None
    with ThreadPoolExecutor(max_workers=2) as pool:
        f_twse = pool.submit(_fetch_twse_market_summary, fetcher)
        f_tpex = pool.submit(_fetch_tpex_full, today, fetcher, checked_at)
        try:
            twse = f_twse.result()
        except Exception:
            twse = None
        try:
            tpex = f_tpex.result()
        except Exception:
            tpex = None

    if twse is None and tpex is None:
        raise IntradayFeedError("upstream_unavailable", 503)

    twse_rankings = twse["rankings"] if twse else {"gainers": [], "decliners": [], "active_value": [], "active_volume": []}
    tpex_gainers = tpex["rankings"]["gainers"] if tpex else []
    tpex_decliners = tpex["rankings"]["decliners"] if tpex else []
    tpex_active = tpex["rankings"]["active"] if tpex else []

    all_gainers = sorted(
        [*twse_rankings["gainers"], *tpex_gainers],
        key=lambda r: (-(r["change_pct"] if r["change_pct"] is not None else -999.0), r["stock_id"]),
    )[:30]
    all_decliners = sorted(
        [*twse_rankings["decliners"], *tpex_decliners],
        key=lambda r: ((r["change_pct"] if r["change_pct"] is not None else 999.0), r["stock_id"]),
    )[:30]
    all_active_value = sorted(
        [*twse_rankings["active_value"], *tpex_active],
        key=lambda r: (-(r["trade_amount"] or 0), r["stock_id"]),
    )[:30]
    all_active_volume = sorted(
        [*twse_rankings["active_volume"], *tpex_active],
        key=lambda r: (-(r["volume_lots"] or 0), r["stock_id"]),
    )[:30]

    both_ok = twse is not None and tpex is not None
    cache_control = "public, max-age=60, s-maxage=300" if both_ok else "public, max-age=30, s-maxage=60"
    board_ttl = 300 if both_ok else 60
    body = {
        "source": "TWSE / TPEx OpenAPI",
        "sources": {
            "twse": {
                "status": "ok" if twse else "unavailable",
                "as_of": twse["as_of"] if twse else None,
                "url": TWSE_OPENAPI_URL,
            },
            "tpex": {
                "status": "ok" if tpex else "unavailable",
                "as_of": tpex["as_of"] if tpex else None,
                "modified_at": tpex["source_modified_at_latest"] if tpex else None,
                "url": TPEX_SOURCE_URL,
            },
        },
        "as_of": (twse["as_of"] if twse else None) or (tpex["as_of"] if tpex else None),
        "fetched_at": _iso_utc(now_fn()),
        "breadth": twse["breadth"] if twse else None,
        "sectors": twse["sectors"] if twse else [],
        "rankings": {
            "all": {
                "gainers": all_gainers,
                "decliners": all_decliners,
                "active_value": all_active_value,
                "active_volume": all_active_volume,
            },
            "twse": twse_rankings,
            "tpex": {
                "gainers": tpex_gainers,
                "decliners": tpex_decliners,
                "active_value": tpex_active,
                "active_volume": sorted(tpex_active, key=lambda r: (-(r["volume_lots"] or 0), r["stock_id"])),
            }
            if tpex
            else {"gainers": [], "decliners": [], "active_value": [], "active_volume": []},
        },
    }
    if use_cache:
        _CACHE.set(cache_key, body, board_ttl, cache_control)
    return body, cache_control


def fetch_tpex_board(
    *,
    fetcher: FetcherFn = _default_fetch_json,
    now_fn: Callable[[], datetime] = _utc_now,
    use_cache: bool = True,
) -> tuple[dict[str, Any], str]:
    cache_key = "tpex_board"
    if use_cache:
        hit = _CACHE.get(cache_key)
        if hit is not None:
            return hit

    checked_at = now_fn()
    today = _taipei_date(checked_at)
    try:
        tpex = _fetch_tpex_full(today, fetcher, checked_at)
    except IntradayFeedError:
        raise
    except Exception as exc:
        raise IntradayFeedError("internal_error", 503) from exc
    cache_control = "public, max-age=60, s-maxage=600"
    body = {
        "source": TPEX_SOURCE,
        "source_url": TPEX_SOURCE_URL,
        "as_of": tpex["as_of"],
        "fetched_at": _iso_utc(now_fn()),
        "source_modified_at": tpex["source_modified_at"],
        "source_modified_at_latest": tpex["source_modified_at_latest"],
        "rankings": tpex["legacyRankings"],
    }
    if use_cache:
        _CACHE.set(cache_key, body, 600, cache_control)
    return body, cache_control
