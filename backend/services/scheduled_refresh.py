from __future__ import annotations

import math
import re
import statistics
from datetime import date, datetime, time, timedelta
from typing import Any, Iterable
from zoneinfo import ZoneInfo

import requests
from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.services.sinotrade_chip_loader import (
    LATEST_SNAPSHOT_MIN_ROWS,
    SNAPSHOT_ROW_FLOOR_POLICY,
)


TAIPEI_TZ = ZoneInfo("Asia/Taipei")
TWSE_HOLIDAY_SCHEDULE_URL = "https://openapi.twse.com.tw/v1/holidaySchedule/holidaySchedule"
TWSE_RWD_HOLIDAY_SCHEDULE_URL = (
    "https://www.twse.com.tw/rwd/zh/holidaySchedule/holidaySchedule"
)
_CLOSED_MARKERS = ("休市", "無交易", "放假", "補假", "停止交易", "不交易")
_OPEN_NAME_MARKERS = ("最後交易日", "開始交易日")
_OPEN_DESC_MARKERS = ("最後交易", "開始交易")
_SAME_DAY_MARKERS = ("當日", "本日")
_CLAUSE_SPLIT_RE = re.compile(r"(?:<br\s*/?>|\r\n|\r|\n|[。；;])+", re.IGNORECASE)
_MONTH_DAY_RANGE_RE = re.compile(
    r"(\d{1,2})\s*月\s*(\d{1,2})\s*日\s*[至到~～\-]\s*(?:(\d{1,2})\s*月\s*)?(\d{1,2})\s*日"
)
_MONTH_DAY_LIST_RE = re.compile(
    r"(\d{1,2})\s*月\s*(\d{1,2})\s*日?\s*[、及與和]\s*(\d{1,2})\s*日"
)
_MONTH_DAY_RE = re.compile(r"(\d{1,2})\s*月\s*(\d{1,2})\s*日")
_MAINFORCE_ROW_FLOOR_SQL = f"""
    CASE
      WHEN k.volume >= {LATEST_SNAPSHOT_MIN_ROWS} THEN {LATEST_SNAPSHOT_MIN_ROWS}
      WHEN CAST(k.volume AS INTEGER) >= 1 THEN CAST(k.volume AS INTEGER)
      ELSE 1
    END
"""


def _meaningful_branch_count_sql(alias: str) -> str:
    return (
        "SUM(CASE WHEN COALESCE("
        + alias
        + ".buy,0)>0 OR COALESCE("
        + alias
        + ".sell,0)>0 THEN 1 ELSE 0 END)"
    )


def taipei_today(now: datetime | None = None) -> date:
    current = now or datetime.now(TAIPEI_TZ)
    if current.tzinfo is None:
        current = current.replace(tzinfo=TAIPEI_TZ)
    return current.astimezone(TAIPEI_TZ).date()


def _parse_roc_calendar_date(raw: Any) -> date | None:
    value = str(raw or "").strip()
    if len(value) == 7 and value.isdigit():
        try:
            return date(int(value[:3]) + 1911, int(value[3:5]), int(value[5:7]))
        except ValueError:
            return None
    if len(value) == 10 and value[4] == "-" and value[7] == "-":
        try:
            return date.fromisoformat(value)
        except ValueError:
            return None
    if len(value) == 8 and value.isdigit():
        try:
            return date(int(value[:4]), int(value[4:6]), int(value[6:8]))
        except ValueError:
            return None
    return None


def calendar_rows_years(rows: Iterable[dict[str, Any]]) -> set[int]:
    years: set[int] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        parsed = _parse_roc_calendar_date(row.get("Date"))
        if parsed is not None:
            years.add(parsed.year)
    return years


def normalize_twse_rwd_holiday_rows(payload: Any) -> list[dict[str, Any]]:
    """Normalize TWSE RWD year-parameterized holiday rows into OpenAPI format."""
    if not isinstance(payload, dict) or str(payload.get("stat") or "").lower() != "ok":
        raise ValueError("TWSE RWD holiday calendar response is not ok")
    raw_rows = payload.get("data")
    if not isinstance(raw_rows, list) or not raw_rows:
        raise ValueError("TWSE RWD holiday calendar payload has no data rows")
    normalized: list[dict[str, Any]] = []
    for entry in raw_rows:
        if not isinstance(entry, (list, tuple)) or len(entry) < 2:
            continue
        parsed = _parse_roc_calendar_date(entry[0])
        if parsed is None:
            continue
        roc_date = f"{parsed.year - 1911:03d}{parsed.month:02d}{parsed.day:02d}"
        name = str(entry[1] or "").strip()
        description = str(entry[2] or "").strip() if len(entry) > 2 else ""
        normalized.append(
            {
                "Date": roc_date,
                "Name": name,
                "Description": description,
            }
        )
    if not normalized:
        raise ValueError("TWSE RWD holiday calendar contained no parseable dates")
    return normalized


def fetch_twse_rwd_holiday_rows(year: int, *, timeout: int = 30) -> list[dict[str, Any]]:
    """Fetch official TWSE holiday rows for a specific AD year."""
    response = requests.get(
        TWSE_RWD_HOLIDAY_SCHEDULE_URL,
        params={"date": f"{int(year):04d}0101", "response": "json"},
        headers={"User-Agent": "Mozilla/5.0 stock-analysis-scheduled-refresh"},
        timeout=timeout,
    )
    response.raise_for_status()
    rows = normalize_twse_rwd_holiday_rows(response.json())
    if int(year) not in calendar_rows_years(rows):
        raise ValueError(f"TWSE RWD holiday calendar does not cover {year}")
    return rows


def fetch_twse_holiday_rows_for_year(
    year: int,
    *,
    timeout: int = 30,
) -> tuple[list[dict[str, Any]], str]:
    """Fetch official TWSE holiday rows covering ``year``.

    TWSE's OpenAPI endpoint switches to the upcoming year in late December,
    dropping current-year holidays such as Dec 25.  Verify that ``year`` is
    actually covered and fall back to TWSE's official year-parameterized RWD
    endpoint whenever OpenAPI has rolled over or is unavailable.
    """
    openapi_error: Exception | None = None
    try:
        response = requests.get(
            TWSE_HOLIDAY_SCHEDULE_URL,
            headers={"User-Agent": "Mozilla/5.0 stock-analysis-scheduled-refresh"},
            timeout=timeout,
        )
        response.raise_for_status()
        rows = response.json()
        if not isinstance(rows, list):
            raise ValueError("TWSE holiday calendar payload is not a list")
        if int(year) in calendar_rows_years(rows):
            return rows, "twse_openapi"
        openapi_error = ValueError(f"TWSE OpenAPI holiday calendar does not cover {year}")
    except Exception as exc:
        openapi_error = exc

    try:
        return fetch_twse_rwd_holiday_rows(int(year), timeout=timeout), "twse_rwd_year"
    except Exception as rwd_exc:
        raise RuntimeError(
            f"TWSE calendar failed for {year}: openapi={openapi_error}; rwd={rwd_exc}"
        ) from rwd_exc


def _clause_applies_to_date(reference: date, clause: str) -> bool:
    """Return True if a closed-market description clause applies to ``reference``."""
    if any(marker in clause for marker in _SAME_DAY_MARKERS):
        return True
    ref_md = (reference.month, reference.day)
    has_explicit_date = False
    for match in _MONTH_DAY_RANGE_RE.finditer(clause):
        has_explicit_date = True
        start_md = (int(match.group(1)), int(match.group(2)))
        end_month = int(match.group(3)) if match.group(3) else start_md[0]
        end_md = (end_month, int(match.group(4)))
        if start_md <= end_md:
            if start_md <= ref_md <= end_md:
                return True
        elif ref_md >= start_md or ref_md <= end_md:
            return True
    for match in _MONTH_DAY_LIST_RE.finditer(clause):
        has_explicit_date = True
        month = int(match.group(1))
        if (month, int(match.group(2))) == ref_md or (month, int(match.group(3))) == ref_md:
            return True
    for match in _MONTH_DAY_RE.finditer(clause):
        has_explicit_date = True
        if (int(match.group(1)), int(match.group(2))) == ref_md:
            return True
    # When explicit dates are named and none covers ``reference``, the clause is
    # informational about other dates (e.g. 2027-02-01 noting 2/2 and 2/3 have
    # no trading). Without explicit dates, fail closed.
    return not has_explicit_date


def is_closed_twse_calendar_row(reference: date, row: dict[str, Any]) -> bool:
    """Return True if a matched TWSE holiday-schedule row marks ``reference`` closed."""
    name = str(row.get("Name") or "").strip()
    description = str(row.get("Description") or "").strip()
    if any(marker in name for marker in _CLOSED_MARKERS):
        return True
    if not any(marker in name for marker in _OPEN_NAME_MARKERS):
        return any(marker in description for marker in _CLOSED_MARKERS)

    # Row Name explicitly marks an open trading day (e.g. 最後交易日 / 開始交易日).
    # Only treat it as closed if a clause in Description closes ``reference`` itself
    # (as in legacy 2021-2022 settlement-only rows such as 2022-01-27).
    clauses: list[str] = []
    for chunk in _CLAUSE_SPLIT_RE.split(description):
        chunk = chunk.strip()
        if not chunk:
            continue
        if any(m in chunk for m in _OPEN_DESC_MARKERS) and any(
            m in chunk for m in _CLOSED_MARKERS
        ):
            clauses.extend(part.strip() for part in re.split(r"[，,]+", chunk) if part.strip())
        else:
            clauses.append(chunk)

    for clause in clauses:
        if any(marker in clause for marker in _CLOSED_MARKERS) and _clause_applies_to_date(
            reference, clause
        ):
            return True
    return False


def market_session_from_calendar_rows(reference: date, rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """Resolve a TWSE session from its official annual open/close calendar."""
    matched: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict) or _parse_roc_calendar_date(row.get("Date")) != reference:
            continue
        matched.append(row)

    default_open = reference.weekday() < 5
    if not matched:
        return {
            "date": reference.isoformat(),
            "is_trading_day": default_open,
            "calendar_match": False,
            "reason": "weekday_default" if default_open else "weekend_default",
        }

    closed = any(is_closed_twse_calendar_row(reference, row) for row in matched)
    return {
        "date": reference.isoformat(),
        "is_trading_day": not closed,
        "calendar_match": True,
        "reason": "official_closed" if closed else "official_open",
        "entries": len(matched),
    }


def twse_market_session(
    reference: date,
    *,
    timeout: int = 30,
    _year_cache: dict[int, tuple[list[dict[str, Any]], str]] | None = None,
) -> dict[str, Any]:
    """Fetch the official TWSE calendar for reference.year with weekday fallback."""
    try:
        if _year_cache is not None and reference.year in _year_cache:
            rows, source = _year_cache[reference.year]
        else:
            rows, source = fetch_twse_holiday_rows_for_year(reference.year, timeout=timeout)
            if _year_cache is not None:
                _year_cache[reference.year] = (rows, source)
        result = market_session_from_calendar_rows(reference, rows)
        result.update({"calendar_source": source, "calendar_fetch_ok": True})
        return result
    except Exception as exc:
        result = market_session_from_calendar_rows(reference, [])
        result.update(
            {
                "calendar_source": "weekday_fallback",
                "calendar_fetch_ok": False,
                "calendar_error": str(exc)[:300],
            }
        )
        return result


def resolve_scheduled_target(
    stage: str,
    *,
    now: datetime | None = None,
    session_resolver: Any = twse_market_session,
) -> tuple[date, dict[str, Any]]:
    """Find the latest session that should be published at a stage cutoff."""
    current = now or datetime.now(TAIPEI_TZ)
    if current.tzinfo is None:
        current = current.replace(tzinfo=TAIPEI_TZ)
    current = current.astimezone(TAIPEI_TZ)
    cutoff = time(13, 30) if stage == "market-close" else time(16, 0)
    candidate = current.date()
    if current.time().replace(tzinfo=None) < cutoff:
        candidate -= timedelta(days=1)

    year_cache: dict[int, tuple[list[dict[str, Any]], str]] = {}
    for _ in range(14):
        if session_resolver is twse_market_session:
            status = twse_market_session(candidate, _year_cache=year_cache)
        else:
            status = session_resolver(candidate)
        if status.get("is_trading_day"):
            status = dict(status)
            status["stage_cutoff"] = cutoff.isoformat(timespec="minutes")
            status["resolved_from"] = current.isoformat(timespec="seconds")
            return candidate, status
        candidate -= timedelta(days=1)
    raise RuntimeError("could not resolve a TWSE trading session within 14 calendar days")


def _scalar(db: Session, query: str, params: dict[str, Any] | None = None) -> Any:
    return db.execute(text(query), params or {}).scalar()


def scheduled_data_snapshot(db: Session, reference: date) -> dict[str, Any]:
    """Return compact freshness and coverage evidence for scheduled cache writers."""
    target = reference.isoformat()
    valid_candle = """
        k.open IS NOT NULL AND k.high IS NOT NULL AND k.low IS NOT NULL AND k.close IS NOT NULL
        AND k.volume IS NOT NULL
        AND k.open > 0 AND k.high > 0 AND k.low > 0 AND k.close > 0 AND k.volume > 0
    """
    four_digit = "LENGTH(stock_id)=4 AND stock_id GLOB '[0-9][0-9][0-9][0-9]'"
    previous_market_rows = db.execute(
        text(
            f"""
            SELECT k.date, COUNT(DISTINCT k.stock_id) AS stocks_n
            FROM kline_technical k
            JOIN stock_basic s ON s.stock_id=k.stock_id
            WHERE k.date < :d
              AND LENGTH(s.stock_id)=4
              AND s.stock_id GLOB '[0-9][0-9][0-9][0-9]'
              AND {valid_candle}
            GROUP BY k.date
            HAVING COUNT(DISTINCT k.stock_id) >= 100
            ORDER BY k.date DESC
            LIMIT 5
            """
        ),
        {"d": target},
    ).fetchall()
    baseline_dates = [str(row[0])[:10] for row in previous_market_rows]
    baseline_kline_counts = [int(row[1] or 0) for row in previous_market_rows]

    def coverage_by_dates(table_name: str, *, minimum_rows: int = 1) -> list[int]:
        if not baseline_dates:
            return []
        placeholders = ",".join(f":d{idx}" for idx in range(len(baseline_dates)))
        params = {f"d{idx}": value for idx, value in enumerate(baseline_dates)}
        params["minimum_rows"] = max(1, int(minimum_rows or 1))
        is_mainforce = table_name == "daily_chip"
        counted_rows = _meaningful_branch_count_sql("t") if is_mainforce else "COUNT(*)"
        required_rows = _MAINFORCE_ROW_FLOOR_SQL if is_mainforce else ":minimum_rows"
        rows = db.execute(
            text(
                f"""
                SELECT trusted.date, COUNT(*)
                FROM (
                  SELECT t.date, t.stock_id
                  FROM {table_name} t
                  JOIN kline_technical k
                    ON k.stock_id=t.stock_id AND k.date=t.date
                  JOIN stock_basic s ON s.stock_id=t.stock_id
                  WHERE t.date IN ({placeholders})
                    AND LENGTH(s.stock_id)=4
                    AND s.stock_id GLOB '[0-9][0-9][0-9][0-9]'
                    AND k.open IS NOT NULL AND k.high IS NOT NULL
                    AND k.low IS NOT NULL AND k.close IS NOT NULL
                    AND k.volume IS NOT NULL
                    AND k.open>0 AND k.high>0 AND k.low>0 AND k.close>0 AND k.volume>0
                  GROUP BY t.date, t.stock_id, k.volume
                  HAVING {counted_rows} >= {required_rows}
                ) trusted
                GROUP BY trusted.date
                """
            ),
            params,
        ).fetchall()
        by_date = {str(row[0])[:10]: int(row[1] or 0) for row in rows}
        return [by_date.get(value, 0) for value in baseline_dates]

    baseline_institutional_counts = coverage_by_dates("institutional_daily")
    baseline_mainforce_counts = coverage_by_dates("daily_chip", minimum_rows=8)

    def latest_trusted_mainforce_date() -> Any:
        recent_dates = [
            row[0]
            for row in db.execute(
                text("SELECT DISTINCT date FROM daily_chip ORDER BY date DESC LIMIT 20")
            ).fetchall()
            if row[0] is not None
        ]
        for candidate_date in recent_dates:
            hit = _scalar(
                db,
                f"""
                SELECT 1
                FROM daily_chip d
                JOIN kline_technical k ON k.stock_id=d.stock_id AND k.date=d.date
                JOIN stock_basic s ON s.stock_id=d.stock_id
                WHERE d.date=:d
                  AND LENGTH(s.stock_id)=4
                  AND s.stock_id GLOB '[0-9][0-9][0-9][0-9]'
                  AND {valid_candle}
                GROUP BY d.stock_id, k.volume
                HAVING {_meaningful_branch_count_sql("d")} >= {_MAINFORCE_ROW_FLOOR_SQL}
                LIMIT 1
                """,
                {"d": str(candidate_date)[:10]},
            )
            if hit is not None:
                return candidate_date
        if len(recent_dates) < 20:
            return None
        return _scalar(
            db,
            f"""
            SELECT MAX(trusted.date)
            FROM (
              SELECT d.date, d.stock_id
              FROM daily_chip d
              JOIN kline_technical k ON k.stock_id=d.stock_id AND k.date=d.date
              JOIN stock_basic s ON s.stock_id=d.stock_id
              WHERE LENGTH(s.stock_id)=4
                AND s.stock_id GLOB '[0-9][0-9][0-9][0-9]'
                AND {valid_candle}
              GROUP BY d.date, d.stock_id, k.volume
              HAVING {_meaningful_branch_count_sql("d")} >= {_MAINFORCE_ROW_FLOOR_SQL}
            ) trusted
            """,
        )

    mainforce_row = db.execute(
        text(
            f"""
            SELECT
              COALESCE(SUM(CASE WHEN per_stock.rows_n >= per_stock.req_n THEN 1 ELSE 0 END), 0),
              COALESCE(SUM(CASE WHEN per_stock.rows_n >= per_stock.req_n THEN per_stock.rows_n ELSE 0 END), 0),
              COALESCE(SUM(CASE WHEN per_stock.rows_n >= :default_floor THEN 1 ELSE 0 END), 0),
              COALESCE(SUM(CASE WHEN per_stock.rows_n >= per_stock.req_n AND per_stock.rows_n < :default_floor THEN 1 ELSE 0 END), 0),
              COALESCE(SUM(CASE WHEN per_stock.rows_n < per_stock.req_n THEN 1 ELSE 0 END), 0)
            FROM (
              SELECT
                d.stock_id,
                {_meaningful_branch_count_sql("d")} AS rows_n,
                {_MAINFORCE_ROW_FLOOR_SQL} AS req_n
              FROM daily_chip d
              JOIN kline_technical k ON k.stock_id=d.stock_id AND k.date=d.date
              JOIN stock_basic s ON s.stock_id=d.stock_id
              WHERE d.date=:d
                AND LENGTH(s.stock_id)=4
                AND s.stock_id GLOB '[0-9][0-9][0-9][0-9]'
                AND {valid_candle}
              GROUP BY d.stock_id, k.volume
            ) per_stock
            """
        ),
        {"d": target, "default_floor": LATEST_SNAPSHOT_MIN_ROWS},
    ).fetchone() or (0, 0, 0, 0, 0)

    snapshot = {
        "target_date": target,
        "stock_count": int(
            _scalar(db, f"SELECT COUNT(*) FROM stock_basic WHERE {four_digit}") or 0
        ),
        "latest_valid_kline_date": _scalar(
            db,
            f"""
            SELECT k.date
            FROM kline_technical k
            JOIN stock_basic s ON s.stock_id=k.stock_id
            WHERE LENGTH(s.stock_id)=4
              AND s.stock_id GLOB '[0-9][0-9][0-9][0-9]'
              AND {valid_candle}
            ORDER BY k.date DESC
            LIMIT 1
            """,
        ),
        "target_kline_stocks": int(
            _scalar(
                db,
                f"""
                SELECT COUNT(DISTINCT k.stock_id)
                FROM kline_technical k
                JOIN stock_basic s ON s.stock_id=k.stock_id
                WHERE k.date=:d
                  AND LENGTH(s.stock_id)=4
                  AND s.stock_id GLOB '[0-9][0-9][0-9][0-9]'
                  AND {valid_candle}
                """,
                {"d": target},
            )
            or 0
        ),
        "latest_institutional_date": _scalar(
            db,
            f"""
            SELECT i.date
            FROM institutional_daily i
            JOIN kline_technical k ON k.stock_id=i.stock_id AND k.date=i.date
            JOIN stock_basic s ON s.stock_id=i.stock_id
            WHERE LENGTH(s.stock_id)=4
              AND s.stock_id GLOB '[0-9][0-9][0-9][0-9]'
              AND {valid_candle}
            ORDER BY i.date DESC
            LIMIT 1
            """,
        ),
        "target_institutional_stocks": int(
            _scalar(
                db,
                f"""
                SELECT COUNT(DISTINCT i.stock_id)
                FROM institutional_daily i
                JOIN kline_technical k ON k.stock_id=i.stock_id AND k.date=i.date
                JOIN stock_basic s ON s.stock_id=i.stock_id
                WHERE i.date=:d
                  AND LENGTH(s.stock_id)=4
                  AND s.stock_id GLOB '[0-9][0-9][0-9][0-9]'
                  AND {valid_candle}
                """,
                {"d": target},
            )
            or 0
        ),
        "latest_mainforce_date": latest_trusted_mainforce_date(),
        "target_mainforce_stocks": int(mainforce_row[0] or 0),
        "target_mainforce_rows": int(mainforce_row[1] or 0),
        "target_mainforce_full_density_stocks": int(mainforce_row[2] or 0),
        "target_mainforce_sparse_valid_stocks": int(mainforce_row[3] or 0),
        "target_mainforce_low_density_stocks": int(mainforce_row[4] or 0),
        "baseline_dates": baseline_dates,
        "baseline_kline_counts": baseline_kline_counts,
        "baseline_institutional_counts": baseline_institutional_counts,
        "baseline_mainforce_counts": baseline_mainforce_counts,
        "baseline_kline_median": (
            float(statistics.median(baseline_kline_counts)) if baseline_kline_counts else None
        ),
        "baseline_institutional_median": (
            float(statistics.median(baseline_institutional_counts))
            if baseline_institutional_counts
            else None
        ),
        "baseline_mainforce_median": (
            float(statistics.median(baseline_mainforce_counts))
            if baseline_mainforce_counts
            else None
        ),
    }
    # Keep the original field for artifact compatibility while exposing the
    # contract name used by the validator and operations documentation.
    snapshot["target_mainforce_below_required_stocks"] = snapshot[
        "target_mainforce_low_density_stocks"
    ]
    return snapshot


def missing_mainforce_stock_ids(db: Session, reference: date) -> list[str]:
    """Return valid four-digit candles with no broker snapshot on a market date."""
    rows = db.execute(
        text(
            """
            SELECT k.stock_id
            FROM kline_technical k
            JOIN stock_basic s ON s.stock_id=k.stock_id
            WHERE k.date=:d
              AND LENGTH(s.stock_id)=4
              AND s.stock_id GLOB '[0-9][0-9][0-9][0-9]'
              AND k.open IS NOT NULL AND k.high IS NOT NULL
              AND k.low IS NOT NULL AND k.close IS NOT NULL
              AND k.volume IS NOT NULL
              AND k.open>0 AND k.high>0 AND k.low>0 AND k.close>0 AND k.volume>0
              AND NOT EXISTS (
                SELECT 1 FROM daily_chip d
                WHERE d.stock_id=k.stock_id AND d.date=k.date
              )
            ORDER BY k.stock_id
            """
        ),
        {"d": reference.isoformat()},
    ).fetchall()
    return [str(row[0]) for row in rows]


def _date_text(value: Any) -> str | None:
    if value is None:
        return None
    return str(value)[:10]


def validate_market_close_snapshot(
    snapshot: dict[str, Any],
    *,
    min_stock_count: int = 1800,
    min_kline_ratio: float = 0.95,
    min_institutional_ratio: float = 0.90,
    min_kline_stocks: int = 1800,
    min_institutional_stocks: int = 1600,
    require_institutional: bool = True,
) -> dict[str, Any]:
    stock_count = int(snapshot.get("stock_count") or 0)
    target = str(snapshot.get("target_date") or "")
    kline_baseline = float(snapshot.get("baseline_kline_median") or 0)
    institutional_baseline = float(snapshot.get("baseline_institutional_median") or 0)
    kline_min = max(min_kline_stocks, math.ceil(kline_baseline * min_kline_ratio))
    institutional_min = max(
        min_institutional_stocks,
        math.ceil(institutional_baseline * min_institutional_ratio),
    )
    errors: list[str] = []
    if stock_count < min_stock_count:
        errors.append(f"stock universe {stock_count} is below required {min_stock_count}")
    if _date_text(snapshot.get("latest_valid_kline_date")) != target:
        errors.append(
            f"latest valid K-line date {_date_text(snapshot.get('latest_valid_kline_date'))} != {target}"
        )
    if int(snapshot.get("target_kline_stocks") or 0) < kline_min:
        errors.append(
            f"target K-line coverage {int(snapshot.get('target_kline_stocks') or 0)} < {kline_min}"
        )
    if require_institutional:
        if _date_text(snapshot.get("latest_institutional_date")) != target:
            errors.append(
                f"latest institutional date {_date_text(snapshot.get('latest_institutional_date'))} != {target}"
            )
        if int(snapshot.get("target_institutional_stocks") or 0) < institutional_min:
            errors.append(
                "target institutional coverage "
                f"{int(snapshot.get('target_institutional_stocks') or 0)} < {institutional_min}"
            )
    return {
        "ok": not errors,
        "errors": errors,
        "thresholds": {
            "min_stock_count": min_stock_count,
            "baseline_kline_median": kline_baseline or None,
            "baseline_institutional_median": institutional_baseline or None,
            "min_kline_stocks": kline_min,
            "min_institutional_stocks": institutional_min,
            "min_kline_ratio": min_kline_ratio,
            "min_institutional_ratio": min_institutional_ratio,
            "require_institutional": require_institutional,
        },
    }


def validate_mainforce_snapshot(
    snapshot: dict[str, Any],
    *,
    min_stock_count: int = 1800,
    min_mainforce_ratio: float = 0.95,
    min_mainforce_stocks: int = 1700,
    current_run: dict[str, Any] | None = None,
) -> dict[str, Any]:
    stock_count = int(snapshot.get("stock_count") or 0)
    target = str(snapshot.get("target_date") or "")
    active_count = int(snapshot.get("target_kline_stocks") or 0)
    baseline = float(snapshot.get("baseline_mainforce_median") or 0)
    coverage_min = max(
        min_mainforce_stocks,
        math.ceil(active_count * min_mainforce_ratio),
        math.ceil(baseline * min_mainforce_ratio),
    )
    errors: list[str] = []
    if stock_count < min_stock_count:
        errors.append(f"stock universe {stock_count} is below required {min_stock_count}")
    if active_count <= 0:
        errors.append(f"no valid K-line universe exists for {target}")
    if _date_text(snapshot.get("latest_mainforce_date")) != target:
        errors.append(
            f"latest mainforce date {_date_text(snapshot.get('latest_mainforce_date'))} != {target}"
        )
    if int(snapshot.get("target_mainforce_stocks") or 0) < coverage_min:
        errors.append(
            f"target mainforce coverage {int(snapshot.get('target_mainforce_stocks') or 0)} < {coverage_min}"
        )
    low_density_stocks = int(
        snapshot.get(
            "target_mainforce_below_required_stocks",
            snapshot.get("target_mainforce_low_density_stocks"),
        )
        or 0
    )
    if low_density_stocks > 0:
        errors.append(
            f"stored mainforce has {low_density_stocks} stocks below their volume-aware row floor"
        )
    if current_run is not None:
        requested = int(current_run.get("stocks_requested") or 0)
        loaded = int(current_run.get("stocks_loaded") or 0)
        failed = int(current_run.get("failed_count") or 0)
        skipped = int(current_run.get("stocks_empty_or_untrusted") or 0)
        row_floor_policy = str(current_run.get("row_floor_policy") or "")
        below_required_rows = int(current_run.get("stocks_below_required_rows") or 0)
        source_counts = current_run.get("source_date_counts") or {}
        current_source_stocks = int(source_counts.get(target) or 0)
        if requested < active_count:
            errors.append(f"current run requested {requested} stocks < active universe {active_count}")
        if requested > 0 and loaded < math.ceil(requested * 0.95):
            errors.append(f"current run loaded {loaded}/{requested} stocks, below 95%")
        if loaded < coverage_min:
            errors.append(f"current run loaded {loaded} stocks < coverage minimum {coverage_min}")
        if requested > 0 and failed > math.floor(requested * 0.05):
            errors.append(f"current run failures {failed} exceed 5% of {requested}")
        if requested > 0 and skipped > math.floor(requested * 0.05):
            errors.append(f"current run empty/untrusted {skipped} exceed 5% of {requested}")
        if current_source_stocks < coverage_min:
            errors.append(
                f"current source-date coverage {current_source_stocks} for {target} < {coverage_min}"
            )
        if row_floor_policy != SNAPSHOT_ROW_FLOOR_POLICY:
            errors.append(
                f"current run row-floor policy {row_floor_policy or 'missing'} != "
                f"{SNAPSHOT_ROW_FLOOR_POLICY}"
            )
        if below_required_rows > 0:
            errors.append(
                f"current run has {below_required_rows} loaded stocks below their required row floor"
            )
    return {
        "ok": not errors,
        "errors": errors,
        "thresholds": {
            "min_stock_count": min_stock_count,
            "active_kline_stocks": active_count,
            "baseline_mainforce_median": baseline or None,
            "min_mainforce_stocks": coverage_min,
            "min_mainforce_ratio": min_mainforce_ratio,
            "default_minimum_rows_per_stock": LATEST_SNAPSHOT_MIN_ROWS,
            "row_floor_policy": SNAPSHOT_ROW_FLOOR_POLICY,
        },
    }


def production_freshness_report(
    db: Session,
    *,
    now: datetime | None = None,
    session_resolver: Any = twse_market_session,
    current_mainforce_run: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate the latest session expected before a production static export."""
    target, session_status = resolve_scheduled_target(
        "final-validate",
        now=now,
        session_resolver=session_resolver,
    )
    snapshot = scheduled_data_snapshot(db, target)
    market = validate_market_close_snapshot(snapshot, require_institutional=True)
    mainforce = validate_mainforce_snapshot(
        snapshot,
        current_run=current_mainforce_run,
    )
    return {
        "ok": market["ok"] and mainforce["ok"],
        "target_date": target.isoformat(),
        "market_session": session_status,
        "snapshot": snapshot,
        "market": market,
        "mainforce": mainforce,
        "errors": [*market["errors"], *mainforce["errors"]],
    }
