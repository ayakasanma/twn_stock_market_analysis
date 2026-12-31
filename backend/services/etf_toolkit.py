"""Market-wide ETF comparison, similarity, dividend, and calculator contract.

The production site is static, so these related tools deliberately share one
market-wide payload instead of creating one asset per ETF or comparison pair.
All calculations read the existing SQLite cache.  Dividend rows and the
missing active-ETF price history are refreshed from TWSE first-party pages;
no data is copied from third-party ETF comparison sites.
"""
from __future__ import annotations

import calendar
import json
import math
import re
import time
from bisect import bisect_right
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from typing import Any, Iterable

import requests
from lxml import html
from sqlalchemy import bindparam, text
from sqlalchemy.orm import Session

from backend.services.bulk_write import upsert_many
from backend.services.etf_holdings_loader import _scoped_etf_ids, select_tracked_etf_ids


TWSE_ETF_DIVIDEND_URL = "https://wwwc.twse.com.tw/zh/ETFortune-institute/dividendList"
# The exchange serves the same institutional table through its main domain.
# GitHub-hosted runners can lose the wwwc connection while www stays reachable.
TWSE_ETF_DIVIDEND_ALTERNATE_URL = "https://www.twse.com.tw/zh/ETFortune-institute/dividendList"
TWSE_STOCK_DAY_URL = "https://www.twse.com.tw/rwd/zh/afterTrading/STOCK_DAY"
DIVIDEND_SOURCE_KEY = "twse_etfortune_dividend"
TOOLKIT_VERSION = 1
PRICE_CURRENT_RATIO = 0.90
DIVIDEND_SOURCE_MIN_ROWS = 500
DIVIDEND_SOURCE_MIN_ETFS = 50
DIVIDEND_SOURCE_MIN_RETAIN_RATIO = 0.80
DIVIDEND_FETCH_MAX_ATTEMPTS = 4
DIVIDEND_FETCH_RETRY_BACKOFF_SECONDS = 30.0
HISTORY_CUTOFF_BUFFER_DAYS = 45
MAX_ANCHOR_LAG_DAYS = 14
_RETURN_HORIZONS: tuple[tuple[str, int, int], ...] = (
    ("1m", 0, 1),
    ("3m", 0, 3),
    ("6m", 0, 6),
    ("1y", 1, 0),
    ("3y", 3, 0),
    ("5y", 5, 0),
)

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
}

_DIVIDEND_UPSERT_SQL = """
INSERT INTO etf_dividend_calendar(
  ex_date, etf_id, etf_name, record_date, payment_date, cash_distribution,
  announced_year, source_url, updated_at
)
VALUES(
  :ex_date, :etf_id, :etf_name, :record_date, :payment_date, :cash_distribution,
  :announced_year, :source_url, :updated_at
)
ON CONFLICT(ex_date, etf_id) DO UPDATE SET
  etf_name=excluded.etf_name,
  record_date=excluded.record_date,
  payment_date=excluded.payment_date,
  cash_distribution=excluded.cash_distribution,
  announced_year=excluded.announced_year,
  source_url=excluded.source_url,
  updated_at=excluded.updated_at
"""

_DIVIDEND_STATE_UPSERT_SQL = """
INSERT INTO etf_dividend_sync_state(
  source_key, coverage_start, coverage_end, row_count, source_row_count,
  tracked_etf_count, covered_etf_count, tracked_etf_ids_json, source_url, updated_at
)
VALUES(
  :source_key, :coverage_start, :coverage_end, :row_count, :source_row_count,
  :tracked_etf_count, :covered_etf_count, :tracked_etf_ids_json, :source_url, :updated_at
)
ON CONFLICT(source_key) DO UPDATE SET
  coverage_start=excluded.coverage_start,
  coverage_end=excluded.coverage_end,
  row_count=excluded.row_count,
  source_row_count=excluded.source_row_count,
  tracked_etf_count=excluded.tracked_etf_count,
  covered_etf_count=excluded.covered_etf_count,
  tracked_etf_ids_json=excluded.tracked_etf_ids_json,
  source_url=excluded.source_url,
  updated_at=excluded.updated_at
"""

_DIVIDEND_COVERAGE_UPSERT_SQL = """
INSERT INTO etf_dividend_coverage(
  etf_id, coverage_start, coverage_end, event_count, source_url, updated_at
)
VALUES(:etf_id, :coverage_start, :coverage_end, :event_count, :source_url, :updated_at)
ON CONFLICT(etf_id) DO UPDATE SET
  coverage_start=excluded.coverage_start,
  coverage_end=excluded.coverage_end,
  event_count=excluded.event_count,
  source_url=excluded.source_url,
  updated_at=excluded.updated_at
"""

_PRICE_UPSERT_SQL = """
INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume)
VALUES(:date, :stock_id, :open, :high, :low, :close, :volume)
ON CONFLICT(date, stock_id) DO UPDATE SET
  open=excluded.open,
  high=excluded.high,
  low=excluded.low,
  close=excluded.close,
  volume=excluded.volume
"""


def _iso_date(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    raw = str(value).strip()[:10]
    try:
        return date.fromisoformat(raw).isoformat()
    except ValueError:
        return None


def _roc_text_date(value: str) -> str | None:
    match = re.search(r"(\d{2,3})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日", str(value or ""))
    if not match:
        return None
    try:
        return date(
            int(match.group(1)) + 1911,
            int(match.group(2)),
            int(match.group(3)),
        ).isoformat()
    except ValueError:
        return None


def _float_or_none(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            out = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return out if math.isfinite(out) else None
    raw = str(value).strip().replace(",", "")
    if not raw or raw in {"--", "-", "N/A"}:
        return None
    try:
        out = float(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    return out if math.isfinite(out) else None


def _valid_kline_ohlcv_sql(alias: str = "") -> str:
    prefix = f"{alias}." if alias else ""
    return " AND ".join(
        (
            f"{prefix}{col} IS NOT NULL AND typeof({prefix}{col}) IN ('integer', 'real') "
            f"AND {prefix}{col} > 0 AND {prefix}{col} < 9e999"
        )
        for col in ("open", "high", "low", "close", "volume")
    )


def parse_twse_etf_dividend_html(page: str) -> list[dict[str, Any]]:
    """Parse the first-party TWSE ETF dividend table into stable fields."""
    if not str(page or "").strip():
        return []
    tree = html.fromstring(page)
    rows: list[dict[str, Any]] = []
    for tr in tree.xpath("//table[@id='myTable']//tbody/tr"):
        cells = [" ".join(td.itertext()).strip() for td in tr.xpath("./td")]
        if len(cells) < 8:
            continue
        etf_id = cells[0].strip()
        ex_date = _roc_text_date(cells[2])
        if not etf_id or not ex_date:
            continue
        announced_raw = re.sub(r"\D", "", cells[7])
        announced_year = None
        if announced_raw:
            year = int(announced_raw)
            announced_year = year + 1911 if year < 1911 else year
        raw_cash = _float_or_none(cells[5])
        cash_distribution = raw_cash if (raw_cash is not None and raw_cash >= 0) else None
        rows.append(
            {
                "etf_id": etf_id,
                "etf_name": cells[1].strip(),
                "ex_date": ex_date,
                "record_date": _roc_text_date(cells[3]),
                "payment_date": _roc_text_date(cells[4]),
                "cash_distribution": cash_distribution,
                "announced_year": announced_year,
            }
        )
    return rows


def _fetch_twse_etf_dividend_rows(
    *,
    params: dict[str, str],
    timeout: int,
    max_attempts: int,
    retry_backoff_seconds: float,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Fetch and parse the first-party dividend page with a bounded retry.

    TWSE e添富 occasionally returns a transient 5xx or an empty HTML body.  A
    single request would make both the 18:25 full export and the first 20:40 ETF
    writer permanently fail acceptance even when the same official response is
    healthy minutes later.  Retrying only this one market-wide request keeps the
    existing source-size, universe, and per-ETF coverage gates unchanged.
    """
    attempts = int(max_attempts)
    backoff = float(retry_backoff_seconds)
    if attempts < 1 or attempts > DIVIDEND_FETCH_MAX_ATTEMPTS:
        raise ValueError(
            "ETF dividend fetch max_attempts must be between 1 and "
            f"{DIVIDEND_FETCH_MAX_ATTEMPTS}"
        )
    if not math.isfinite(backoff) or backoff < 0 or backoff > 300:
        raise ValueError("ETF dividend fetch retry_backoff_seconds must be between 0 and 300")

    retry_errors: list[dict[str, Any]] = []
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        source_url = (
            TWSE_ETF_DIVIDEND_URL if attempt % 2 else TWSE_ETF_DIVIDEND_ALTERNATE_URL
        )
        try:
            response = requests.get(
                source_url,
                params=params,
                headers=_HEADERS,
                timeout=timeout,
            )
            response.raise_for_status()
            response.encoding = "utf-8"
            parsed = parse_twse_etf_dividend_html(response.text)
            if not parsed:
                raise ValueError("TWSE ETF dividend page returned no parseable rows")
            return parsed, {
                "attempts_completed": attempt,
                "retry_count": attempt - 1,
                "retry_errors": retry_errors,
                "source_url": source_url,
            }
        except (requests.RequestException, ValueError) as exc:
            last_error = exc
            retry_errors.append(
                {
                    "attempt": attempt,
                    "source_url": source_url,
                    "error_type": type(exc).__name__,
                    "error": str(exc)[:300],
                }
            )
            if attempt < attempts and backoff:
                time.sleep(backoff * (2 ** (attempt - 1)))

    assert last_error is not None
    detail = (
        "TWSE ETF dividend page remained unavailable or empty after "
        f"{attempts} attempts; existing cache preserved; last error: {last_error}"
    )
    if isinstance(last_error, ValueError):
        raise ValueError(detail) from last_error
    raise RuntimeError(detail) from last_error


def _resolve_dividend_duplicate(
    previous: dict[str, Any],
    candidate: dict[str, Any],
    *,
    key: tuple[str, str],
) -> dict[str, Any]:
    """Resolve only the known, unambiguous duplicate shape in TWSE e添富.

    The official page can repeat one ex-date with an older incomplete row.  A
    cash-bearing row whose announced year agrees with the ex-date is the
    authoritative event.  Conflicting non-null cash amounts remain a hard
    failure so the refresh cannot silently choose a distribution value.
    """
    if previous == candidate:
        return previous

    try:
        ex_year = int(str(key[1])[:4])
    except (TypeError, ValueError):
        raise ValueError(f"TWSE ETF dividend page returned invalid duplicate key {key}")

    rows = [previous, candidate]
    cash_rows = [row for row in rows if _float_or_none(row.get("cash_distribution")) is not None]
    if len(cash_rows) == 2:
        left_cash = float(cash_rows[0]["cash_distribution"])
        right_cash = float(cash_rows[1]["cash_distribution"])
        if not math.isclose(left_cash, right_cash, rel_tol=0.0, abs_tol=1e-9):
            raise ValueError(f"TWSE ETF dividend page returned conflicting duplicate row for {key}")

    authoritative = [
        row
        for row in cash_rows
        if int(row.get("announced_year") or 0) == ex_year
    ]
    if len(authoritative) == 1:
        return authoritative[0]

    # Same-cash duplicates are harmless only when one row has the clearly
    # stronger ex-year match or all material fields are otherwise identical.
    if len(cash_rows) == 2:
        year_matched = [row for row in cash_rows if int(row.get("announced_year") or 0) == ex_year]
        if len(year_matched) == 1:
            return year_matched[0]
        material_fields = ("etf_name", "record_date", "payment_date", "cash_distribution", "announced_year")
        if all(previous.get(field) == candidate.get(field) for field in material_fields):
            return previous

    raise ValueError(f"TWSE ETF dividend page returned conflicting duplicate row for {key}")


def load_etf_dividend_calendar(
    db: Session,
    *,
    etf_ids: Iterable[str] | None = None,
    as_of: date | None = None,
    history_years: int = 5,
    timeout: int = 45,
    min_source_rows: int = DIVIDEND_SOURCE_MIN_ROWS,
    min_source_etfs: int = DIVIDEND_SOURCE_MIN_ETFS,
    max_fetch_attempts: int = DIVIDEND_FETCH_MAX_ATTEMPTS,
    retry_backoff_seconds: float = DIVIDEND_FETCH_RETRY_BACKOFF_SECONDS,
) -> dict[str, Any]:
    """Refresh tracked ETF cash-distribution events from TWSE ETF e添富."""
    target = as_of or date.today()
    ids = {
        str(value).strip()
        for value in (etf_ids or select_tracked_etf_ids(db, include_passive=True, passive_limit=30))
        if str(value).strip()
    }
    if not ids:
        return {
            "status": "no_tracked_etfs",
            "source": "TWSE ETF e添富",
            "source_url": TWSE_ETF_DIVIDEND_URL,
            "tracked_etfs": 0,
            "rows_loaded": 0,
        }
    known_ids = {
        str(row[0])
        for row in db.execute(text("SELECT etf_id FROM etf_basic")).fetchall()
        if row[0]
    }
    unknown_ids = sorted(ids - known_ids)
    if unknown_ids:
        raise ValueError(
            "tracked ETF dividend universe is not present in the current TWSE ETF master: "
            + ", ".join(unknown_ids[:10])
        )
    previous_state = db.execute(
        text(
            """
            SELECT row_count, source_row_count, tracked_etf_count, tracked_etf_ids_json
            FROM etf_dividend_sync_state WHERE source_key=:source_key
            """
        ),
        {"source_key": DIVIDEND_SOURCE_KEY},
    ).fetchone()
    previous_row_count = int(previous_state[0] or 0) if previous_state else 0
    previous_source_row_count = int(previous_state[1] or 0) if previous_state else 0
    try:
        previous_ids = {
            str(value)
            for value in json.loads(str(previous_state[3] or "[]"))
            if str(value)
        } if previous_state else set()
    except (TypeError, ValueError, json.JSONDecodeError):
        previous_ids = set()
    clamped_years = max(1, min(int(history_years), 10))
    buffered_start = target - timedelta(days=366 * clamped_years + HISTORY_CUTOFF_BUFFER_DAYS)
    start_year = min(target.year - clamped_years, buffered_start.year)
    end_year = target.year + 1
    params = {"startDate": str(start_year), "endDate": str(end_year)}
    parsed, fetch_report = _fetch_twse_etf_dividend_rows(
        params=params,
        timeout=timeout,
        max_attempts=max_fetch_attempts,
        retry_backoff_seconds=retry_backoff_seconds,
    )
    staged_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for row in parsed:
        key = (str(row["etf_id"]), str(row["ex_date"]))
        previous = staged_by_key.get(key)
        staged_by_key[key] = (
            _resolve_dividend_duplicate(previous, row, key=key)
            if previous is not None
            else row
        )
    parsed = list(staged_by_key.values())
    source_url = str(fetch_report["source_url"])
    filtered = [row for row in parsed if row["etf_id"] in ids]
    source_etf_count = len({str(row["etf_id"]) for row in parsed})
    required_source_rows = max(
        max(1, int(min_source_rows)),
        math.ceil(previous_source_row_count * DIVIDEND_SOURCE_MIN_RETAIN_RATIO)
        if previous_source_row_count
        else 0,
    )
    if len(parsed) < required_source_rows:
        raise ValueError(
            "TWSE ETF dividend source is incomplete: "
            f"{len(parsed)} rows; required {required_source_rows} "
            f"(previous {previous_source_row_count}); "
            "existing cache preserved"
        )
    required_source_etfs = max(1, int(min_source_etfs))
    if source_etf_count < required_source_etfs:
        raise ValueError(
            "TWSE ETF dividend source is incomplete: "
            f"{source_etf_count} ETF identifiers; required {required_source_etfs}; "
            "existing cache preserved"
        )
    if len(previous_ids) >= 20 and len(ids) < math.ceil(len(previous_ids) * 0.8):
        raise ValueError(
            f"tracked ETF dividend universe shrank from {len(previous_ids)} to {len(ids)}; existing cache preserved"
        )
    if (
        previous_ids == ids
        and previous_row_count >= 10
        and len(filtered) < math.ceil(previous_row_count * DIVIDEND_SOURCE_MIN_RETAIN_RATIO)
    ):
        raise ValueError(
            f"tracked ETF dividend rows collapsed from {previous_row_count} to {len(filtered)}; "
            "existing cache preserved"
        )
    now_s = datetime.now().isoformat(timespec="seconds")
    coverage_start = date(start_year, 1, 1).isoformat()
    coverage_end = date(end_year, 12, 31).isoformat()

    batch = [
        {
            **row,
            "source_url": source_url,
            "updated_at": now_s,
        }
        for row in filtered
    ]
    event_counts: dict[str, int] = defaultdict(int)
    for row in filtered:
        event_counts[str(row["etf_id"])] += 1
    coverage_batch = [
        {
            "etf_id": etf_id,
            "coverage_start": coverage_start,
            "coverage_end": coverage_end,
            "event_count": event_counts.get(etf_id, 0),
            "source_url": source_url,
            "updated_at": now_s,
        }
        for etf_id in sorted(ids)
    ]

    # Only after the staged payload and its universe pass every check do we
    # atomically replace the covered range and its per-ETF authority rows.
    try:
        for etf_id in sorted(ids):
            db.execute(
                text(
                    """
                    DELETE FROM etf_dividend_calendar
                    WHERE etf_id=:etf_id AND ex_date BETWEEN :start AND :end
                    """
                ),
                {"etf_id": etf_id, "start": coverage_start, "end": coverage_end},
            )
        db.execute(text("DELETE FROM etf_dividend_coverage"))
        if batch:
            upsert_many(db, _DIVIDEND_UPSERT_SQL, batch, commit=False)
        upsert_many(db, _DIVIDEND_COVERAGE_UPSERT_SQL, coverage_batch, commit=False)
        db.execute(
            text(_DIVIDEND_STATE_UPSERT_SQL),
            {
                "source_key": DIVIDEND_SOURCE_KEY,
                "coverage_start": coverage_start,
                "coverage_end": coverage_end,
                "row_count": len(filtered),
                "source_row_count": len(parsed),
                "tracked_etf_count": len(ids),
                "covered_etf_count": len(coverage_batch),
                "tracked_etf_ids_json": json.dumps(sorted(ids), ensure_ascii=False),
                "source_url": source_url,
                "updated_at": now_s,
            },
        )
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {
        "status": "success",
        "source": "TWSE ETF e添富",
        "source_url": source_url,
        "coverage_start": coverage_start,
        "coverage_end": coverage_end,
        "tracked_etfs": len(ids),
        "covered_etfs": len(coverage_batch),
        "coverage_ratio": round(len(coverage_batch) / len(ids), 4),
        "source_rows": len(parsed),
        "source_etfs": source_etf_count,
        "fetch": fetch_report,
        "required_source_rows": required_source_rows,
        "required_source_etfs": required_source_etfs,
        "rows_loaded": len(filtered),
    }


def etf_price_freshness_report(
    db: Session,
    *,
    etf_ids: Iterable[str],
    target_date: date,
    min_current_ratio: float = PRICE_CURRENT_RATIO,
) -> dict[str, Any]:
    """Validate exact target-session price freshness for each eligible ETF."""
    ids = list(dict.fromkeys(str(value).strip() for value in etf_ids if str(value).strip()))
    if not ids:
        return {
            "ok": False,
            "target_date": target_date.isoformat(),
            "eligible_etf_count": 0,
            "current_etf_count": 0,
            "required_current_etf_count": 0,
            "current_ratio": 0.0,
            "items": [],
            "errors": ["no tracked ETFs are eligible for the price freshness gate"],
        }
    listed_dates = {
        str(row[0]): _iso_date(row[1])
        for row in db.execute(text("SELECT etf_id, listed_date FROM etf_basic")).fetchall()
        if str(row[0]) in set(ids)
    }
    latest_stmt = text(
        f"""
        SELECT stock_id, MAX(date)
        FROM kline_technical
        WHERE stock_id IN :ids
          AND {_valid_kline_ohlcv_sql()}
        GROUP BY stock_id
        """
    ).bindparams(bindparam("ids", expanding=True))
    latest_by_id = {
        str(row[0]): _iso_date(row[1])
        for row in db.execute(latest_stmt, {"ids": ids}).fetchall()
    }
    target_iso = target_date.isoformat()
    items: list[dict[str, Any]] = []
    current_count = 0
    eligible_count = 0
    distribution: dict[str, int] = defaultdict(int)
    for etf_id in ids:
        listed = listed_dates.get(etf_id)
        latest = latest_by_id.get(etf_id)
        if listed and listed > target_iso:
            status = "not_yet_listed"
            eligible = False
            lag = None
        else:
            eligible = True
            eligible_count += 1
            if latest == target_iso:
                status = "current"
                current_count += 1
                lag = 0
            elif latest is None:
                status = "missing"
                lag = None
            elif latest > target_iso:
                status = "unexpected_future_date"
                lag = None
            else:
                status = "stale"
                lag = (target_date - date.fromisoformat(latest)).days
        if latest:
            distribution[latest] += 1
        items.append(
            {
                "etf_id": etf_id,
                "listed_date": listed,
                "eligible": eligible,
                "target_date": target_iso,
                "latest_date": latest,
                "lag_calendar_days": lag,
                "status": status,
                "label": "已更新" if status == "current" else ("尚未上市" if status == "not_yet_listed" else "資料待補"),
            }
        )
    ratio = max(0.0, min(float(min_current_ratio), 1.0))
    required = math.ceil(eligible_count * ratio) if eligible_count else 0
    ok = eligible_count > 0 and current_count >= required
    errors = [] if ok else [
        f"ETF target-session price coverage {current_count}/{eligible_count}; required {required} for {target_iso}"
    ]
    return {
        "ok": ok,
        "target_date": target_iso,
        "minimum_current_ratio": ratio,
        "eligible_etf_count": eligible_count,
        "current_etf_count": current_count,
        "required_current_etf_count": required,
        "current_ratio": round(current_count / eligible_count, 4) if eligible_count else 0.0,
        "stale_etf_count": sum(1 for item in items if item["status"] == "stale"),
        "missing_etf_count": sum(1 for item in items if item["status"] == "missing"),
        "not_yet_listed_etf_count": sum(1 for item in items if item["status"] == "not_yet_listed"),
        "latest_date_distribution": dict(sorted(distribution.items(), reverse=True)),
        "items": items,
        "errors": errors,
    }


def refresh_etf_price_history(
    db: Session,
    *,
    etf_ids: Iterable[str] | None = None,
    as_of: date | None = None,
    max_workers: int = 4,
    bootstrap_years: int = 5,
    overlap_days: int = 65,
    min_current_ratio: float = PRICE_CURRENT_RATIO,
    target_retry_attempts: int = 2,
    retry_backoff_seconds: float = 1.0,
) -> dict[str, Any]:
    """Backfill/refresh tracked ETF OHLCV from TWSE STOCK_DAY.

    Active ETF identifiers such as ``00981A`` are intentionally absent from
    the four-digit whole-market loader.  On a cold cache they receive history
    back to listing (bounded to five years).  An underfilled passive ETF gets
    a smaller 400-day bootstrap; established symbols refresh a 65-day overlap.
    """
    target = as_of or date.today()
    ids = [
        str(value).strip()
        for value in (etf_ids or select_tracked_etf_ids(db, include_passive=True, passive_limit=30))
        if str(value).strip()
    ]
    ids = list(dict.fromkeys(ids))
    if not ids:
        return {
            "status": "failed",
            "etf_requested": 0,
            "etf_loaded": 0,
            "rows_upserted": 0,
            "coverage_ok": False,
            "freshness": {"ok": False, "items": [], "errors": ["no tracked ETFs"]},
            "errors": ["no tracked ETFs"],
        }

    basic = {
        str(row[0]): {
            "listed_date": _iso_date(row[1]),
            "is_active": bool(row[2]),
        }
        for row in db.execute(text("SELECT etf_id, listed_date, is_active FROM etf_basic")).fetchall()
        if str(row[0]) in set(ids)
    }
    existing_stmt = text(
        """
        SELECT stock_id, COUNT(*), MAX(date)
        FROM kline_technical
        WHERE stock_id IN :ids
        GROUP BY stock_id
        """
    ).bindparams(bindparam("ids", expanding=True))
    existing = {
        str(row[0]): {"count": int(row[1] or 0), "latest": _iso_date(row[2])}
        for row in db.execute(existing_stmt, {"ids": ids}).fetchall()
    }

    tasks: list[tuple[str, date]] = []
    for etf_id in ids:
        info = basic.get(etf_id, {})
        count = int(existing.get(etf_id, {}).get("count") or 0)
        if count < 20:
            days = (
                366 * max(1, min(int(bootstrap_years), 5)) + HISTORY_CUTOFF_BUFFER_DAYS
                if info.get("is_active")
                else 400
            )
            start = target - timedelta(days=days)
            listed = _iso_date(info.get("listed_date"))
            if listed:
                start = max(start, date.fromisoformat(listed))
        else:
            start = target - timedelta(days=max(35, int(overlap_days)))
        tasks.append((etf_id, start))

    # Import lazily to keep the ETF contract independent of refresh-pipeline
    # imports and to reuse the project's tested ROC-date/volume conversion.
    from backend.services.public_data_loader import _fetch_twse_stock_day, _recompute_kline_indicators

    def _validated_rows(
        etf_id: str,
        rows: Iterable[dict[str, Any]],
        *,
        start: date,
        end: date,
    ) -> list[dict[str, Any]]:
        valid_rows: list[dict[str, Any]] = []
        for row in rows:
            values = [_float_or_none(row.get(key)) for key in ("open", "high", "low", "close")]
            volume = _float_or_none(row.get("volume"))
            if any(value is None or value <= 0 for value in values) or volume is None or volume < 1 or int(volume) <= 0:
                continue
            row_date = _iso_date(row.get("date"))
            if not row_date or row_date < start.isoformat() or row_date > end.isoformat():
                continue
            valid_rows.append(
                {
                    "date": row_date,
                    "stock_id": etf_id,
                    "open": values[0],
                    "high": values[1],
                    "low": values[2],
                    "close": values[3],
                    "volume": int(volume),
                }
            )
        return valid_rows

    def _fetch_requests(
        requests_to_run: list[tuple[str, date, date]],
        *,
        workers: int,
    ) -> tuple[dict[str, list[dict[str, Any]]], dict[str, str]]:
        fetched_rows: dict[str, list[dict[str, Any]]] = {}
        fetch_errors: dict[str, str] = {}
        if not requests_to_run:
            return fetched_rows, fetch_errors
        with ThreadPoolExecutor(max_workers=max(1, min(int(workers), 6))) as pool:
            futures = {
                pool.submit(_fetch_twse_stock_day, etf_id, start, end): (etf_id, start, end)
                for etf_id, start, end in requests_to_run
            }
            for future in as_completed(futures):
                etf_id, start, end = futures[future]
                try:
                    rows = _validated_rows(etf_id, future.result(), start=start, end=end)
                    if rows:
                        fetched_rows[etf_id] = rows
                    else:
                        fetch_errors[etf_id] = "TWSE STOCK_DAY returned no valid positive OHLCV"
                except Exception as exc:
                    fetch_errors[etf_id] = str(exc)[:200]
        return fetched_rows, fetch_errors

    # Fetch the exact target session first.  A cold multi-year request can issue
    # dozens of monthly calls per symbol and make the target month the first
    # casualty of TWSE throttling.  Keeping this phase to one monthly request per
    # ETF also lets transient empty/non-JSON responses be retried without
    # repeating the optional history backfill.
    pending_target = list(ids)
    target_rows_by_id: dict[str, list[dict[str, Any]]] = {}
    target_errors: dict[str, str] = {}
    target_attempt_counts = {etf_id: 0 for etf_id in ids}
    retry_recovered_ids: set[str] = set()
    retries = max(0, min(int(target_retry_attempts), 3))
    target_workers = max(1, min(int(max_workers), 2))
    for attempt in range(retries + 1):
        if not pending_target:
            break
        if attempt and retry_backoff_seconds > 0:
            time.sleep(float(retry_backoff_seconds) * (2 ** (attempt - 1)))
        attempt_workers = target_workers if attempt == 0 else 1
        for etf_id in pending_target:
            target_attempt_counts[etf_id] += 1
        fetched_now, errors_now = _fetch_requests(
            [(etf_id, target, target) for etf_id in pending_target],
            workers=attempt_workers,
        )
        for etf_id, rows in fetched_now.items():
            target_rows_by_id[etf_id] = rows
            target_errors.pop(etf_id, None)
            if attempt:
                retry_recovered_ids.add(etf_id)
        for etf_id, error in errors_now.items():
            target_errors[etf_id] = error
        pending_target = [etf_id for etf_id in pending_target if etf_id not in target_rows_by_id]

    target_batch = [row for rows in target_rows_by_id.values() for row in rows]
    if target_batch:
        upsert_many(db, _PRICE_UPSERT_SQL, target_batch, commit=False)
        db.commit()
    target_freshness = etf_price_freshness_report(
        db,
        etf_ids=ids,
        target_date=target,
        min_current_ratio=min_current_ratio,
    )

    target_failures = [
        {"phase": "target", "etf_id": etf_id, "error": target_errors.get(etf_id, "target row unavailable")}
        for etf_id in pending_target
    ]
    target_report = {
        "requested": len(ids),
        "loaded": len(target_rows_by_id),
        "rows_upserted": len(target_batch),
        "coverage_ok": target_freshness["ok"],
        "current_etfs": target_freshness["current_etf_count"],
        "required_current_etfs": target_freshness["required_current_etf_count"],
        "attempts_completed": max(target_attempt_counts.values(), default=0),
        "retried_etfs": sum(1 for count in target_attempt_counts.values() if count > 1),
        "retry_recovered_etfs": len(retry_recovered_ids),
        "failed_etfs": len(pending_target),
        "failed": target_failures,
    }

    # If exact-session coverage still fails after targeted retries, stop before
    # the expensive history phase.  This preserves the 90% publication gate and
    # leaves the successful target rows ready for the next retrying workflow.
    if not target_freshness["ok"]:
        if target_rows_by_id:
            _recompute_kline_indicators(db, sorted(target_rows_by_id))
        return {
            "status": "failed",
            "source": "TWSE STOCK_DAY",
            "source_url": TWSE_STOCK_DAY_URL,
            "target_date": target.isoformat(),
            "etf_requested": len(ids),
            "etf_loaded": len(target_rows_by_id),
            "rows_upserted": len(target_batch),
            "target_fetch": target_report,
            "history_backfill": {
                "status": "skipped_target_coverage_failed",
                "requested": 0,
                "loaded": 0,
                "rows_upserted": 0,
                "failed": [],
            },
            "failed": target_failures,
            "coverage_ok": False,
            "freshness": target_freshness,
            "errors": target_freshness["errors"],
        }

    # The target day is already durable.  History ends on the preceding day so
    # a slow/partial backfill cannot overwrite or delay the freshness-critical
    # row.  It remains best-effort and is bounded by the existing listing/five-
    # year/400-day/65-day windows above.
    history_end = target - timedelta(days=1)
    history_requests = [
        (etf_id, start, history_end)
        for etf_id, start in tasks
        if start <= history_end
    ]
    history_rows_by_id, history_errors = _fetch_requests(
        history_requests,
        workers=max_workers,
    )
    history_batch = [row for rows in history_rows_by_id.values() for row in rows]
    if history_batch:
        upsert_many(db, _PRICE_UPSERT_SQL, history_batch, commit=False)
        db.commit()
    loaded_ids = set(target_rows_by_id) | set(history_rows_by_id)
    if loaded_ids:
        _recompute_kline_indicators(db, sorted(loaded_ids))
    freshness = etf_price_freshness_report(
        db,
        etf_ids=ids,
        target_date=target,
        min_current_ratio=min_current_ratio,
    )
    history_failures = [
        {"phase": "history", "etf_id": etf_id, "error": error}
        for etf_id, error in sorted(history_errors.items())
    ]
    history_report = {
        "status": "success" if not history_failures else "partial",
        "requested": len(history_requests),
        "loaded": len(history_rows_by_id),
        "rows_upserted": len(history_batch),
        "failed": history_failures,
    }
    all_failures = target_failures + history_failures
    return {
        "status": "success" if freshness["ok"] else "failed",
        "source": "TWSE STOCK_DAY",
        "source_url": TWSE_STOCK_DAY_URL,
        "target_date": target.isoformat(),
        "etf_requested": len(ids),
        "etf_loaded": len(loaded_ids),
        "rows_upserted": len(target_batch) + len(history_batch),
        "target_fetch": target_report,
        "history_backfill": history_report,
        "failed": all_failures,
        "coverage_ok": freshness["ok"],
        "freshness": freshness,
        "errors": freshness["errors"],
    }


def _round(value: float | None, digits: int = 2) -> float | None:
    if value is None or not math.isfinite(value):
        return None
    return round(value, digits)


def _pct_change(start: float | None, end: float | None) -> float | None:
    if start is None or end is None:
        return None
    if not (math.isfinite(start) and math.isfinite(end)) or start <= 0 or end <= 0:
        return None
    try:
        result = (end / start - 1.0) * 100.0
    except OverflowError:
        return None
    return result if math.isfinite(result) else None


def _max_drawdown(values: list[float]) -> float | None:
    clean_values = [v for v in values if v is not None and math.isfinite(v)]
    if len(clean_values) < 2:
        return None
    peak = clean_values[0]
    worst = 0.0
    for value in clean_values:
        peak = max(peak, value)
        if peak > 0:
            ratio = value / peak - 1.0
            if math.isfinite(ratio):
                worst = min(worst, ratio)
    result = worst * 100.0
    return result if math.isfinite(result) else None


def _annualized_volatility(values: list[float]) -> float | None:
    returns: list[float] = []
    for i in range(1, len(values)):
        prev = values[i - 1]
        cur = values[i]
        if prev is None or cur is None or not (math.isfinite(prev) and math.isfinite(cur)) or prev <= 0:
            continue
        try:
            daily_return = cur / prev - 1.0
        except OverflowError:
            return None
        if not math.isfinite(daily_return):
            return None
        returns.append(daily_return)
    if len(returns) < 20:
        return None
    try:
        mean = sum(returns) / len(returns)
        if not math.isfinite(mean):
            return None
        variance = sum((value - mean) ** 2 for value in returns) / (len(returns) - 1)
        if not math.isfinite(variance):
            return None
        annualized = math.sqrt(max(variance, 0.0)) * math.sqrt(252.0) * 100.0
    except OverflowError:
        return None
    return annualized if math.isfinite(annualized) else None


def _cagr(start_value: float, end_value: float, start_date: str, end_date: str) -> float | None:
    try:
        days = (date.fromisoformat(end_date) - date.fromisoformat(start_date)).days
    except ValueError:
        return None
    if (
        days < 180
        or not (math.isfinite(start_value) and math.isfinite(end_value))
        or start_value <= 0
        or end_value <= 0
    ):
        return None
    try:
        result = ((end_value / start_value) ** (365.25 / days) - 1.0) * 100.0
    except OverflowError:
        return None
    return result if math.isfinite(result) else None


def _subtract_calendar_horizon(anchor: date, *, years: int = 0, months: int = 0) -> date:
    """Subtract exact calendar years/months, clamping day to the target month's length."""
    total_months = anchor.year * 12 + (anchor.month - 1) - (years * 12 + months)
    target_year, zero_based_month = divmod(total_months, 12)
    target_month = zero_based_month + 1
    max_day = calendar.monthrange(target_year, target_month)[1]
    return date(target_year, target_month, min(anchor.day, max_day))


def _find_anchor_bar_index(
    bar_dates: list[str],
    anchor_date: date,
    *,
    max_lag_days: int = MAX_ANCHOR_LAG_DAYS,
) -> int | None:
    """Return index of the latest bar <= anchor_date within max_lag_days, else None."""
    if len(bar_dates) < 2:
        return None
    idx = bisect_right(bar_dates, anchor_date.isoformat()) - 1
    if idx < 0 or idx >= len(bar_dates) - 1:
        return None
    lag_days = (anchor_date - date.fromisoformat(bar_dates[idx])).days
    if lag_days < 0 or lag_days > max_lag_days:
        return None
    return idx


def _performance_payload(
    bars: list[tuple[str, float]],
    dividends: dict[str, float | None],
    *,
    dividend_coverage_start: str | None,
    dividend_coverage_end: str | None,
) -> dict[str, Any]:
    if not bars:
        return {
            "status": "unavailable",
            "reason": "no_valid_kline",
            "first_date": None,
            "last_date": None,
            "trading_days": 0,
            "weekly_series": [],
            "returns": {},
            "has_missing_cash_distribution": False,
            "missing_cash_ex_dates": [],
            "total_return_unavailable_reason": None,
        }

    bars = sorted(bars)
    last_boundary = 0
    boundary_reasons: list[str] = []
    for index in range(1, len(bars)):
        prev_date, prev_close = bars[index - 1]
        current_date, current_close = bars[index]
        gap = (date.fromisoformat(current_date) - date.fromisoformat(prev_date)).days
        raw_return = current_close / prev_close - 1.0 if prev_close > 0 else 0.0
        if gap > 14 or abs(raw_return) > 0.35:
            last_boundary = index
            if gap > 14:
                boundary_reasons.append("calendar_gap")
            if abs(raw_return) > 0.35:
                boundary_reasons.append("raw_price_discontinuity")
    continuous = bars[last_boundary:]

    first_date = continuous[0][0]
    last_date = continuous[-1][0]
    missing_cash_ex_dates: list[str] = []
    sorted_dividends: list[tuple[str, float]] = []
    for ex_d, cash in dividends.items():
        parsed_cash = _float_or_none(cash)
        if parsed_cash is None or parsed_cash < 0:
            if first_date <= ex_d <= last_date:
                missing_cash_ex_dates.append(ex_d)
        else:
            sorted_dividends.append((ex_d, parsed_cash))
    missing_cash_ex_dates.sort()
    sorted_dividends.sort()
    has_missing_cash_distribution = bool(missing_cash_ex_dates)

    range_covered = bool(
        dividend_coverage_start
        and dividend_coverage_end
        and dividend_coverage_start <= first_date
        and dividend_coverage_end >= last_date
    )
    coverage_ready = range_covered and not has_missing_cash_distribution
    div_idx = 0
    div_len = len(sorted_dividends)
    total_return_overflowed = False
    total_indices: list[float | None] = []
    running_total: float | None = 100.0 if coverage_ready else None
    for index, (bar_date, close) in enumerate(continuous):
        if index == 0:
            while div_idx < div_len and sorted_dividends[div_idx][0] <= bar_date:
                div_idx += 1
            total_indices.append(running_total)
            continue
        prev_close = continuous[index - 1][1]
        period_div = 0.0
        while div_idx < div_len and sorted_dividends[div_idx][0] <= bar_date:
            period_div += sorted_dividends[div_idx][1]
            div_idx += 1
        if running_total is not None and prev_close > 0:
            try:
                next_total = running_total * ((close + period_div) / prev_close)
            except OverflowError:
                next_total = float("inf")
            if math.isfinite(next_total):
                running_total = next_total
            else:
                running_total = None
                total_return_overflowed = True
        total_indices.append(running_total)

    if total_return_overflowed:
        coverage_ready = False
        total_indices = [None] * len(continuous)

    weekly: dict[tuple[int, int], list[Any]] = {}
    for (bar_date, close), total_index in zip(continuous, total_indices):
        iso = date.fromisoformat(bar_date).isocalendar()
        weekly[(iso.year, iso.week)] = [bar_date, round(close, 4), _round(total_index, 6)]

    bar_dates = [bar_date for bar_date, _close in continuous]
    last_bar_date = date.fromisoformat(last_date)
    returns: dict[str, dict[str, float | None]] = {}
    for key, years, months in _RETURN_HORIZONS:
        anchor_date = _subtract_calendar_horizon(last_bar_date, years=years, months=months)
        start_index = _find_anchor_bar_index(bar_dates, anchor_date)
        if start_index is None:
            returns[key] = {"price_pct": None, "total_return_pct": None}
            continue
        price_pct = _pct_change(continuous[start_index][1], continuous[-1][1])
        total_pct = _pct_change(total_indices[start_index], total_indices[-1])
        returns[key] = {
            "price_pct": _round(price_pct),
            "total_return_pct": _round(total_pct),
        }
    current_year = last_bar_date.year
    first_current_year_index = next(
        (idx for idx, bar_date in enumerate(bar_dates) if date.fromisoformat(bar_date).year == current_year),
        len(continuous) - 1,
    )
    if first_current_year_index <= 0:
        returns["ytd"] = {"price_pct": None, "total_return_pct": None}
    else:
        ytd_base_index = first_current_year_index - 1
        returns["ytd"] = {
            "price_pct": _round(_pct_change(continuous[ytd_base_index][1], continuous[-1][1])),
            "total_return_pct": _round(_pct_change(total_indices[ytd_base_index], total_indices[-1])),
        }
    returns["available_history"] = {
        "price_pct": _round(_pct_change(continuous[0][1], continuous[-1][1])),
        "total_return_pct": _round(_pct_change(total_indices[0], total_indices[-1])),
    }

    price_values = [close for _bar_date, close in continuous]
    total_values = [value for value in total_indices if value is not None]
    preferred_values = total_values if coverage_ready else price_values
    price_volatility = _annualized_volatility(price_values)
    total_volatility = _annualized_volatility(total_values) if coverage_ready else None
    price_drawdown = _max_drawdown(price_values)
    total_drawdown = _max_drawdown(total_values) if coverage_ready else None
    cagr_price = _cagr(
        continuous[0][1], continuous[-1][1], first_date, last_date
    )
    cagr_total = (
        _cagr(total_indices[0], total_indices[-1], first_date, last_date)
        if coverage_ready and total_indices[0] is not None and total_indices[-1] is not None
        else None
    )
    history_span_days = (
        date.fromisoformat(last_date) - date.fromisoformat(first_date)
    ).days
    return {
        "status": "ready" if len(continuous) >= 21 else "limited",
        "reason": None if len(continuous) >= 21 else "fewer_than_21_trading_days",
        "first_date": first_date,
        "last_date": last_date,
        "trading_days": len(continuous),
        "history_span_days": history_span_days,
        "history_span_years": _round(history_span_days / 365.25, 3),
        "continuity_start": first_date,
        "discontinuity_detected": bool(last_boundary),
        "discontinuity_reasons": sorted(set(boundary_reasons)),
        "basis": "cash_distribution_total_return" if coverage_ready else "unadjusted_price_return",
        "cash_distribution_adjusted": coverage_ready,
        "has_missing_cash_distribution": has_missing_cash_distribution,
        "missing_cash_ex_dates": missing_cash_ex_dates,
        "total_return_unavailable_reason": (
            None
            if coverage_ready
            else (
                "numeric_overflow"
                if total_return_overflowed
                else (
                    "missing_cash_distribution"
                    if (range_covered and has_missing_cash_distribution)
                    else "incomplete_dividend_coverage"
                )
            )
        ),
        "split_adjusted": False,
        "latest_close": round(continuous[-1][1], 4),
        "weekly_series": list(weekly.values()),
        "returns": returns,
        "annualized_price_return_pct": _round(cagr_price),
        "annualized_total_return_pct": _round(cagr_total),
        "annualized_volatility_pct": _round(_annualized_volatility(preferred_values)),
        "max_drawdown_pct": _round(_max_drawdown(preferred_values)),
        "risk_basis": "total_return" if coverage_ready else "price",
        "price_annualized_volatility_pct": _round(price_volatility),
        "total_return_annualized_volatility_pct": _round(total_volatility),
        "price_max_drawdown_pct": _round(price_drawdown),
        "total_return_max_drawdown_pct": _round(total_drawdown),
    }


def _distribution_frequency(count: int) -> str | None:
    if count <= 0:
        return None
    if count == 1:
        return "annual"
    if count == 2:
        return "semiannual"
    if 3 <= count <= 4:
        return "quarterly"
    if 5 <= count <= 7:
        return "bimonthly_or_irregular"
    if count >= 10:
        return "monthly"
    return "irregular"


def _toolkit_expected_price_date(db: Session, explicit: date | None) -> date:
    if explicit is not None:
        return explicit
    try:
        row = db.execute(
            text(
                f"""
                SELECT MAX(k.date)
                FROM kline_technical k
                JOIN stock_basic s ON s.stock_id=k.stock_id
                WHERE LENGTH(k.stock_id)=4 AND k.stock_id GLOB '[0-9][0-9][0-9][0-9]'
                  AND {_valid_kline_ohlcv_sql("k")}
                """
            )
        ).fetchone()
        resolved = _iso_date(row[0] if row else None)
        if resolved:
            return date.fromisoformat(resolved)
    except Exception:
        pass
    row = db.execute(
        text(
            f"""
            SELECT MAX(date) FROM kline_technical
            WHERE {_valid_kline_ohlcv_sql()}
            """
        )
    ).fetchone()
    resolved = _iso_date(row[0] if row else None)
    return date.fromisoformat(resolved) if resolved else date.today()


def etf_toolkit_payload(db: Session, *, as_of: date | None = None, max_years: int = 5) -> dict[str, Any]:
    """Build the one-asset ETF comparison workbench contract."""
    target = _toolkit_expected_price_date(db, as_of)
    scoped_ids = _scoped_etf_ids(db, include_passive=True, passive_limit=30)
    if scoped_ids is None:
        holding_ids = [
            str(row[0])
            for row in db.execute(text("SELECT DISTINCT etf_id FROM etf_holdings ORDER BY etf_id")).fetchall()
        ]
        ids = list(dict.fromkeys(holding_ids))
    elif scoped_ids:
        # The current ETF master selection is the product/release universe.  Old
        # holdings snapshots may contain retired or formerly top-30 funds and must
        # not silently expand the dividend/freshness denominator.  Preserve
        # select_tracked_etf_ids() active-first ordering for pair orientation stability.
        tracked_ids = select_tracked_etf_ids(db, include_passive=True, passive_limit=30)
        scoped_set = set(scoped_ids)
        ids = list(dict.fromkeys(eid for eid in tracked_ids if eid in scoped_set))
    else:
        # TWSE metadata is present with zero tracked domestic equity ETFs:
        # keep ids empty so untracked inverse/overseas ETFs never leak into toolkit.
        ids = []
    if not ids:
        return {
            "version": TOOLKIT_VERSION,
            "as_of": None,
            "availability": {
                "performance": "unavailable",
                "similarity": "unavailable",
                "dividend_calendar": "unavailable",
                "retirement_calculator": "unavailable",
            },
            "performance": {"items": []},
            "similarity": {"pairs": []},
            "dividend_calendar": {"items": []},
            "retirement_calculator": {"items": []},
            "sources": [],
        }
    id_set = set(ids)

    basic_rows = db.execute(
        text(
            """
            SELECT etf_id, name, issuer, fund_type, is_active, listed_date, units_outstanding
            FROM etf_basic ORDER BY is_active DESC, etf_id
            """
        )
    ).fetchall()
    basics = {
        str(row[0]): {
            "etf_id": str(row[0]),
            "name": str(row[1] or ""),
            "issuer": str(row[2] or ""),
            "fund_type": str(row[3] or ""),
            "is_active": bool(row[4]),
            "listed_date": _iso_date(row[5]),
            "units_outstanding": _float_or_none(row[6]),
        }
        for row in basic_rows
        if str(row[0]) in id_set
    }

    latest_holdings_rows = db.execute(
        text(
            """
            SELECT h.etf_id, h.date, h.stock_id, h.stock_name, h.weight_pct
            FROM etf_holdings h
            WHERE h.date=(SELECT MAX(h2.date) FROM etf_holdings h2 WHERE h2.etf_id=h.etf_id)
            ORDER BY h.etf_id, h.weight_pct DESC, h.stock_id
            """
        )
    ).fetchall()
    holdings: dict[str, dict[str, Any]] = defaultdict(lambda: {"date": None, "weights": {}, "names": {}})
    for etf_id, holding_date, stock_id, stock_name, weight_pct in latest_holdings_rows:
        eid = str(etf_id)
        if eid not in id_set:
            continue
        weight = _float_or_none(weight_pct)
        if weight is None or weight <= 0:
            continue
        holdings[eid]["date"] = _iso_date(holding_date)
        holdings[eid]["weights"][str(stock_id)] = weight
        holdings[eid]["names"][str(stock_id)] = str(stock_name or "")

    clamped_years = max(1, min(int(max_years), 10))
    cutoff = target - timedelta(days=366 * clamped_years + HISTORY_CUTOFF_BUFFER_DAYS)
    price_stmt = text(
        f"""
        SELECT stock_id, date, close
        FROM kline_technical
        WHERE stock_id IN :ids AND date>=:cutoff
          AND {_valid_kline_ohlcv_sql()}
        ORDER BY stock_id, date
        """
    ).bindparams(bindparam("ids", expanding=True))
    price_rows = db.execute(price_stmt, {"ids": ids, "cutoff": cutoff.isoformat()}).fetchall()
    prices: dict[str, list[tuple[str, float]]] = defaultdict(list)
    for etf_id, price_date, close in price_rows:
        close_value = _float_or_none(close)
        date_value = _iso_date(price_date)
        if date_value and close_value and close_value > 0:
            prices[str(etf_id)].append((date_value, close_value))

    try:
        state_row = db.execute(
            text(
                """
                SELECT coverage_start, coverage_end, row_count, source_row_count,
                       tracked_etf_count, covered_etf_count, tracked_etf_ids_json,
                       source_url, updated_at
                FROM etf_dividend_sync_state WHERE source_key=:source_key
                """
            ),
            {"source_key": DIVIDEND_SOURCE_KEY},
        ).fetchone()
        coverage_rows = db.execute(
            text(
                """
                SELECT etf_id, coverage_start, coverage_end, event_count, source_url, updated_at
                FROM etf_dividend_coverage
                WHERE etf_id IN :ids
                ORDER BY etf_id
                """
            ).bindparams(bindparam("ids", expanding=True)),
            {"ids": ids},
        ).fetchall()
        dividend_rows = db.execute(
            text(
                """
                SELECT ex_date, etf_id, etf_name, record_date, payment_date,
                       cash_distribution, announced_year, source_url
                FROM etf_dividend_calendar
                WHERE etf_id IN :ids
                ORDER BY ex_date, etf_id
                """
            ).bindparams(bindparam("ids", expanding=True)),
            {"ids": ids},
        ).fetchall()
    except Exception:
        state_row = None
        coverage_rows = []
        dividend_rows = []
    coverage_start = _iso_date(state_row[0]) if state_row else None
    coverage_end = _iso_date(state_row[1]) if state_row else None
    dividend_updated_at = str(state_row[8]) if state_row else None
    persisted_dividend_source = str(state_row[7]) if state_row and state_row[7] else None
    dividend_source_url = (
        persisted_dividend_source
        if persisted_dividend_source in {TWSE_ETF_DIVIDEND_URL, TWSE_ETF_DIVIDEND_ALTERNATE_URL}
        else None
    )
    try:
        state_universe = {
            str(value)
            for value in json.loads(str(state_row[6] or "[]"))
            if str(value)
        } if state_row else set()
    except (TypeError, ValueError, json.JSONDecodeError):
        state_universe = set()
    coverage_by_etf: dict[str, dict[str, Any]] = {}
    for row in coverage_rows:
        etf_id = str(row[0])
        start = _iso_date(row[1])
        end = _iso_date(row[2])
        authoritative = bool(
            etf_id in state_universe
            and start
            and end
            and start == coverage_start
            and end == coverage_end
        )
        coverage_by_etf[etf_id] = {
            "etf_id": etf_id,
            "status": "covered" if authoritative else "missing",
            "label": "已更新" if authoritative else "資料待補",
            "coverage_start": start if authoritative else None,
            "coverage_end": end if authoritative else None,
            "event_count": int(row[3] or 0) if authoritative else None,
            "source_url": str(row[4] or TWSE_ETF_DIVIDEND_URL) if authoritative else None,
            "updated_at": str(row[5]) if authoritative and row[5] else None,
        }
    for etf_id in ids:
        coverage_by_etf.setdefault(
            etf_id,
            {
                "etf_id": etf_id,
                "status": "missing",
                "label": "資料待補",
                "coverage_start": None,
                "coverage_end": None,
                "event_count": None,
                "source_url": None,
                "updated_at": None,
            },
        )
    dividends_by_etf: dict[str, list[dict[str, Any]]] = defaultdict(list)
    dividend_cash_by_date: dict[str, dict[str, float | None]] = defaultdict(dict)
    for row in dividend_rows:
        ex_date = _iso_date(row[0])
        eid = str(row[1])
        if not ex_date:
            continue
        raw_cash = _float_or_none(row[5])
        cash = raw_cash if (raw_cash is not None and raw_cash >= 0) else None
        announced_year_val: int | None = None
        if row[6] is not None and not isinstance(row[6], bool):
            try:
                announced_year_val = int(row[6])
            except (TypeError, ValueError, OverflowError):
                announced_year_val = None
        event = {
            "ex_date": ex_date,
            "etf_id": eid,
            "etf_name": str(row[2] or basics.get(eid, {}).get("name") or ""),
            "record_date": _iso_date(row[3]),
            "payment_date": _iso_date(row[4]),
            "cash_distribution": cash,
            "announced_year": announced_year_val,
            "source_url": str(row[7] or TWSE_ETF_DIVIDEND_URL),
        }
        dividends_by_etf[eid].append(event)
        dividend_cash_by_date[eid][ex_date] = cash

    performance_items: list[dict[str, Any]] = []
    performance_by_id: dict[str, dict[str, Any]] = {}
    calculator_items: list[dict[str, Any]] = []
    calendar_items: list[dict[str, Any]] = []
    seen_calendar_keys: set[tuple[str, str]] = set()
    price_freshness = etf_price_freshness_report(
        db,
        etf_ids=ids,
        target_date=target,
    )
    freshness_by_etf = {
        str(item["etf_id"]): item for item in price_freshness.get("items") or []
    }

    for etf_id in ids:
        basic = basics.get(
            etf_id,
            {
                "etf_id": etf_id,
                "name": "",
                "issuer": "",
                "fund_type": "",
                "is_active": False,
                "listed_date": None,
                "units_outstanding": None,
            },
        )
        dividend_coverage = coverage_by_etf[etf_id]
        perf = _performance_payload(
            prices.get(etf_id, []),
            dividend_cash_by_date.get(etf_id, {}),
            dividend_coverage_start=dividend_coverage.get("coverage_start"),
            dividend_coverage_end=dividend_coverage.get("coverage_end"),
        )
        perf_dividend_coverage = {
            **dividend_coverage,
            "has_missing_cash_distribution": bool(perf.get("has_missing_cash_distribution")),
            "missing_cash_ex_dates": list(perf.get("missing_cash_ex_dates") or []),
        }
        series_status = str(perf.get("status") or "unavailable")
        series_reason = perf.get("reason")
        freshness = freshness_by_etf.get(
            etf_id,
            {
                "etf_id": etf_id,
                "target_date": target.isoformat(),
                "latest_date": perf.get("last_date"),
                "status": "missing",
                "label": "資料待補",
            },
        )
        freshness_status = str(freshness.get("status") or "missing")
        if freshness_status == "current":
            data_status = series_status
            data_reason = series_reason
            data_label = "已更新"
        elif freshness_status == "not_yet_listed":
            data_status = "not_applicable"
            data_reason = "not_yet_listed"
            data_label = "尚未上市"
        elif freshness_status == "missing":
            data_status = "unavailable"
            data_reason = "no_current_price"
            data_label = "資料待補"
        else:
            data_status = "stale"
            data_reason = f"price_{freshness_status}"
            data_label = "資料待補"
        holding = holdings.get(etf_id, {"date": None, "weights": {}, "names": {}})
        latest_close = _float_or_none(perf.get("latest_close"))
        units = _float_or_none(basic.get("units_outstanding"))
        raw_units_mv = (
            units * latest_close
            if units is not None and units > 0 and latest_close is not None and latest_close > 0
            else None
        )
        estimated_units_mv = (
            round(raw_units_mv) if raw_units_mv is not None and math.isfinite(raw_units_mv) else None
        )

        calculation_as_of = date.fromisoformat(perf["last_date"]) if perf.get("last_date") else target
        one_year_ago = calculation_as_of - timedelta(days=365)
        dividend_ttm_covered = bool(
            dividend_coverage.get("status") == "covered"
            and dividend_coverage.get("coverage_start")
            and dividend_coverage.get("coverage_end")
            and dividend_coverage["coverage_start"] <= one_year_ago.isoformat()
            and dividend_coverage["coverage_end"] >= calculation_as_of.isoformat()
        )
        past_year_all_events = [
            event
            for event in dividends_by_etf.get(etf_id, [])
            if one_year_ago.isoformat() < event["ex_date"] <= calculation_as_of.isoformat()
        ]
        past_year_missing_cash_events = [
            event
            for event in past_year_all_events
            if event.get("cash_distribution") is None
            or not math.isfinite(float(event["cash_distribution"]))
            or float(event["cash_distribution"]) < 0
        ]
        dividend_ttm_complete = dividend_ttm_covered and not past_year_missing_cash_events
        past_year_events = past_year_all_events if dividend_ttm_complete else []
        paid_past_year_events = [
            event for event in past_year_events if float(event["cash_distribution"]) > 0
        ]
        trailing_cash = sum(
            (float(event["cash_distribution"]) for event in paid_past_year_events),
            0.0,
        )
        if dividend_ttm_complete and math.isfinite(trailing_cash):
            trailing_cash_value: float | None = _round(float(trailing_cash), 4)
            trailing_yield_value: float | None = (
                _round(float(trailing_cash) / latest_close * 100.0)
                if latest_close is not None and latest_close > 0
                else None
            )
            has_trailing_distribution: bool | None = bool(paid_past_year_events and trailing_cash > 0)
            dividend_data_status = "ready"
        else:
            paid_past_year_events = []
            trailing_cash_value = None
            trailing_yield_value = None
            has_trailing_distribution = None
            dividend_data_status = "資料待補"
        distribution_events_365d = len(paid_past_year_events)
        distribution_frequency = _distribution_frequency(distribution_events_365d)

        perf.update(
            {
                **basic,
                "status": data_status,
                "reason": data_reason,
                "data_label": data_label,
                "series_status": series_status,
                "series_reason": series_reason,
                "freshness": freshness,
                "dividend_coverage": perf_dividend_coverage,
                "holding_date": holding.get("date"),
                "holding_count": len(holding.get("weights") or {}),
                "holding_weight_coverage_pct": _round(sum((holding.get("weights") or {}).values())),
                "estimated_units_market_value_twd": estimated_units_mv,
                "trailing_cash_distribution_twd": trailing_cash_value,
                "trailing_cash_distribution_yield_pct": trailing_yield_value,
                "distribution_events_365d": distribution_events_365d,
                "distribution_frequency": distribution_frequency,
                "dividend_data_status": dividend_data_status,
                "has_trailing_distribution": has_trailing_distribution,
            }
        )
        performance_items.append(perf)
        performance_by_id[etf_id] = perf

        annual_price_return = _float_or_none(perf.get("annualized_price_return_pct"))
        annual_total_return = _float_or_none(perf.get("annualized_total_return_pct"))
        history_span_days = int(perf.get("history_span_days") or 0)
        reference_return = annual_total_return if annual_total_return is not None else annual_price_return
        reference_basis = (
            "cash_distribution_total_return_cagr"
            if annual_total_return is not None
            else ("unadjusted_price_cagr" if annual_price_return is not None else None)
        )
        auto_fill_return = bool(
            history_span_days >= 1095
            and freshness_status == "current"
            and reference_return is not None
        )
        suggested_return = reference_return if auto_fill_return else None
        suggestion_basis = reference_basis if auto_fill_return else None
        calculator_items.append(
            {
                "etf_id": etf_id,
                "name": basic.get("name"),
                "calculation_as_of": calculation_as_of.isoformat(),
                "suggested_annual_return_pct": _round(suggested_return),
                "suggestion_basis": suggestion_basis,
                "default_annual_return_pct": 6.0,
                "minimum_auto_fill_years": 3,
                "auto_fill_return": auto_fill_return,
                "suggestion_auto_fill": auto_fill_return,
                "history_days": history_span_days,
                "history_years": _round(history_span_days / 365.25, 3),
                "reference_annual_return_pct": _round(reference_return),
                "reference_basis": reference_basis,
                "annual_price_return_pct": _round(annual_price_return),
                "trailing_cash_distribution_twd": trailing_cash_value,
                "trailing_cash_distribution_yield_pct": trailing_yield_value,
                "distribution_events_365d": distribution_events_365d,
                "distribution_frequency": distribution_frequency,
                "dividend_data_status": dividend_data_status,
                "has_trailing_distribution": has_trailing_distribution,
                "dividend_coverage": perf_dividend_coverage,
                "inputs_editable": True,
            }
        )

        etf_cov_start = dividend_coverage.get("coverage_start") or coverage_start
        etf_cov_end = dividend_coverage.get("coverage_end") or coverage_end
        for event in dividends_by_etf.get(etf_id, []):
            if etf_cov_start and event["ex_date"] < etf_cov_start:
                continue
            if etf_cov_end and event["ex_date"] > etf_cov_end:
                continue
            cal_key = (event["ex_date"], etf_id)
            if cal_key in seen_calendar_keys:
                continue
            seen_calendar_keys.add(cal_key)
            event_cash = _float_or_none(event.get("cash_distribution"))
            event_yield = (
                event_cash / latest_close * 100.0
                if event_cash is not None
                and event_cash >= 0
                and latest_close is not None
                and latest_close > 0
                else None
            )
            calendar_items.append(
                {
                    **event,
                    "is_active": bool(basic.get("is_active")),
                    "days_until_ex_date": (date.fromisoformat(event["ex_date"]) - target).days,
                    "cash_distribution_to_latest_close_pct": _round(event_yield),
                }
            )

    normalized_holdings: dict[str, tuple[dict[str, float], dict[str, float], float, float]] = {}
    for etf_id in ids:
        raw_weights = {
            key: value
            for key, value in (holdings.get(etf_id, {}).get("weights") or {}).items()
            if isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value)
            and value > 0
        }
        if not raw_weights:
            continue
        total_w = sum(raw_weights.values())
        if total_w <= 0 or not math.isfinite(total_w):
            continue
        norm_w = {key: value / total_w for key, value in raw_weights.items()}
        if not all(math.isfinite(value) and value >= 0 for value in norm_w.values()):
            continue
        sq_sum = sum(value * value for value in norm_w.values())
        if not math.isfinite(sq_sum) or sq_sum <= 0:
            continue
        l2_norm = math.sqrt(sq_sum)
        if not math.isfinite(l2_norm) or l2_norm <= 0:
            continue
        normalized_holdings[etf_id] = (raw_weights, norm_w, total_w, l2_norm)

    pairs: list[dict[str, Any]] = []
    for left_index, left_id in enumerate(ids):
        left_entry = normalized_holdings.get(left_id)
        if left_entry is None:
            continue
        left_raw, left, left_total, left_norm = left_entry
        for right_id in ids[left_index + 1 :]:
            right_entry = normalized_holdings.get(right_id)
            if right_entry is None:
                continue
            right_raw, right, right_total, right_norm = right_entry
            common = set(left) & set(right)
            union = set(left) | set(right)
            weighted_overlap = sum(min(left[key], right[key]) for key in common) * 100.0
            dot = sum(left[key] * right[key] for key in common)
            denom = left_norm * right_norm
            cosine = (
                dot / denom * 100.0
                if math.isfinite(dot) and math.isfinite(denom) and denom > 0
                else None
            )
            if not math.isfinite(weighted_overlap):
                weighted_overlap = None
            if cosine is not None and not math.isfinite(cosine):
                cosine = None
            common_rows = sorted(
                (
                    {
                        "stock_id": key,
                        "stock_name": holdings[left_id]["names"].get(key)
                        or holdings[right_id]["names"].get(key)
                        or "",
                        "left_weight_pct": _round(left[key] * 100.0),
                        "right_weight_pct": _round(right[key] * 100.0),
                        "left_normalized_weight_pct": _round(left[key] * 100.0),
                        "right_normalized_weight_pct": _round(right[key] * 100.0),
                        "raw_left_weight_pct": _round(left_raw.get(key)),
                        "raw_right_weight_pct": _round(right_raw.get(key)),
                        "overlap_weight_pct": _round(min(left[key], right[key]) * 100.0),
                    }
                    for key in common
                ),
                key=lambda row: -(row["overlap_weight_pct"] or 0.0),
            )
            quality_ready = (
                math.isfinite(left_total)
                and math.isfinite(right_total)
                and min(left_total, right_total) >= 60.0
                and weighted_overlap is not None
                and cosine is not None
            )
            pairs.append(
                {
                    "left_etf_id": left_id,
                    "right_etf_id": right_id,
                    "left_holding_date": holdings[left_id].get("date"),
                    "right_holding_date": holdings[right_id].get("date"),
                    "quality": "ready" if quality_ready else "low_weight_coverage",
                    "left_weight_coverage_pct": _round(left_total),
                    "right_weight_coverage_pct": _round(right_total),
                    "weighted_overlap_pct": _round(weighted_overlap),
                    "cosine_similarity_pct": _round(cosine),
                    "holding_jaccard_pct": _round(len(common) / len(union) * 100.0 if union else None),
                    "common_holding_count": len(common),
                    "union_holding_count": len(union),
                    "top_common_holdings": common_rows[:5],
                }
            )
    pairs.sort(key=lambda row: (-(row["weighted_overlap_pct"] or 0.0), row["left_etf_id"], row["right_etf_id"]))

    best_matches: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for pair in pairs:
        if pair.get("quality") != "ready":
            continue
        overlap = _float_or_none(pair.get("weighted_overlap_pct"))
        if overlap is None:
            continue
        left_d = pair.get("left_holding_date")
        right_d = pair.get("right_holding_date")
        same_date = bool(left_d and right_d and left_d == right_d)
        best_matches[pair["left_etf_id"]].append(
            {
                "etf_id": pair["right_etf_id"],
                "weighted_overlap_pct": overlap,
                "_same_date": same_date,
            }
        )
        best_matches[pair["right_etf_id"]].append(
            {
                "etf_id": pair["left_etf_id"],
                "weighted_overlap_pct": overlap,
                "_same_date": same_date,
            }
        )
    for item in performance_items:
        ranked_matches = sorted(
            best_matches.get(item["etf_id"], []),
            key=lambda row: (not row["_same_date"], -(row["weighted_overlap_pct"] or 0.0), row["etf_id"]),
        )[:3]
        item["best_similarity_matches"] = [
            {
                "etf_id": row["etf_id"],
                "weighted_overlap_pct": row["weighted_overlap_pct"],
            }
            for row in ranked_matches
        ]

    performance_items.sort(key=lambda row: (not row.get("is_active"), row.get("etf_id") or ""))
    calculator_items.sort(key=lambda row: row["etf_id"])
    calendar_items.sort(key=lambda row: (row["ex_date"], row["etf_id"]))
    latest_dates = [str(row.get("last_date")) for row in performance_items if row.get("last_date")]
    latest_dates += [str(holdings[eid].get("date")) for eid in ids if holdings.get(eid, {}).get("date")]
    payload_as_of = max(latest_dates) if latest_dates else None
    performance_ready = sum(1 for row in performance_items if row.get("status") == "ready")
    current_price_count = int(price_freshness.get("current_etf_count") or 0)
    if price_freshness.get("ok") and performance_ready:
        performance_availability = "ready"
    elif current_price_count:
        performance_availability = "limited" if price_freshness.get("ok") else "stale"
    elif int(price_freshness.get("stale_etf_count") or 0):
        performance_availability = "stale"
    else:
        performance_availability = "unavailable"
    similarity_ready = len({eid for pair in pairs for eid in (pair["left_etf_id"], pair["right_etf_id"])})
    similarity_ready_pairs = sum(1 for pair in pairs if pair.get("quality") == "ready")
    calendar_covered_count = sum(
        1 for etf_id in ids if coverage_by_etf[etf_id].get("status") == "covered"
    )
    calendar_ready = bool(ids) and calendar_covered_count == len(ids)
    calendar_status = "ready" if calendar_ready else ("partial" if calendar_covered_count else "unavailable")
    retirement_auto_fill_count = sum(1 for item in calculator_items if item.get("auto_fill_return"))

    return {
        "version": TOOLKIT_VERSION,
        "as_of": payload_as_of,
        "availability": {
            "performance": performance_availability,
            "performance_etf_count": performance_ready,
            "performance_expected_date": target.isoformat(),
            "performance_current_etf_count": current_price_count,
            "performance_eligible_etf_count": int(price_freshness.get("eligible_etf_count") or 0),
            "performance_current_ratio": price_freshness.get("current_ratio"),
            "similarity": "ready" if similarity_ready_pairs else ("limited" if pairs else "unavailable"),
            "similarity_etf_count": similarity_ready,
            "similarity_ready_pair_count": similarity_ready_pairs,
            "dividend_calendar": calendar_status,
            "dividend_covered_etf_count": calendar_covered_count,
            "dividend_tracked_etf_count": len(ids),
            "retirement_calculator": "ready" if current_price_count else "unavailable",
            "retirement_auto_fill_etf_count": retirement_auto_fill_count,
        },
        "performance": {
            "series_frequency": "weekly_last_valid_session",
            "max_history_years": max(1, min(int(max_years), 10)),
            "default_basis": "cash_distribution_total_return_when_covered_else_unadjusted_price",
            "expected_price_date": target.isoformat(),
            "freshness": price_freshness,
            "items": performance_items,
        },
        "similarity": {
            "method": "latest-holdings normalized weighted overlap; cosine and holding-set Jaccard are supplementary",
            "pair_count": len(pairs),
            "pairs": pairs,
        },
        "dividend_calendar": {
            "status": calendar_status,
            "source_url": dividend_source_url,
            "coverage_start": coverage_start,
            "coverage_end": coverage_end,
            "updated_at": dividend_updated_at,
            "tracked_etf_count": len(ids),
            "covered_etf_count": calendar_covered_count,
            "coverage_ratio": _round(calendar_covered_count / len(ids) * 100.0 if ids else None),
            "coverage_by_etf": [coverage_by_etf[etf_id] for etf_id in sorted(ids)],
            "item_count": len(calendar_items),
            "items": calendar_items,
        },
        "retirement_calculator": {
            "method": "client-side compound projection with user-editable assumptions",
            "contribution_frequencies": ["monthly", "quarterly", "annual"],
            "return_note": (
                "A historical CAGR auto-fills only with at least three years of current price history. "
                "Shorter samples remain a visible reference while the editable default stays at 6%. "
                "They are historical scenarios, not forecasts."
            ),
            "items": calculator_items,
        },
        "sources": [
            {
                "name": "TWSE STOCK_DAY",
                "url": TWSE_STOCK_DAY_URL,
                "covers": ["official ETF OHLCV"],
            },
            {
                "name": "TWSE ETF e添富",
                "url": dividend_source_url or TWSE_ETF_DIVIDEND_URL,
                "covers": ["ex-dividend date", "record date", "payment date", "cash distribution per unit"],
            },
            {
                "name": "stored ETF holdings snapshots",
                "url": None,
                "covers": ["latest holdings similarity"],
                "note": "Holding changes describe manager allocation changes, not investor fund flows.",
            },
        ],
        "caveats": [
            "Price history is not split-adjusted; a raw move over 35% or a calendar gap over 14 days starts a new comparison segment.",
            "Cash-distribution total return is available only when the official dividend coverage spans the complete price segment.",
            "Estimated units market value is units outstanding multiplied by latest close; it is not official NAV or AUM.",
        ],
    }
