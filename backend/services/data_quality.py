from __future__ import annotations

import json
import math
import re
import statistics
import uuid
from datetime import date, datetime, timedelta
from typing import Any, Iterable

from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.services.sql_compat import FOUR_DIGIT_STOCK_SQL, is_postgres, table_columns


MIN_NEIGHBORS = 5
THOUSAND_SCALE_RATIO = 300.0
SCALED_PLAUSIBILITY_MIN = 0.10
SCALED_PLAUSIBILITY_MAX = 10.0

MAINFORCE_HISTORY_AUDIT_LOOKBACK_SESSIONS = 20
MAINFORCE_HISTORY_MIN_COVERAGE_RATIO = 0.95
MAINFORCE_HISTORY_SEVERE_GAP_RATIO = 0.85
MAINFORCE_HISTORY_MIN_SESSION_KLINE_STOCKS = 100
MAINFORCE_HISTORY_DEFAULT_ROW_FLOOR = 8


def _finite_number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return out if math.isfinite(out) else None


def _sanitize_json_finite(obj: Any) -> Any:
    """Recursively replace non-finite floats with None so strict JSON (allow_nan=False) always succeeds."""
    if obj is None or isinstance(obj, bool):
        return obj
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _sanitize_json_finite(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json_finite(v) for v in obj]
    return obj


def is_thousand_scale_volume_outlier(volume: int | float | None, neighbors: Iterable[int | float]) -> bool:
    """Return true only for an isolated share-vs-lot (x1000) volume mismatch."""
    vol = _finite_number(volume)
    if vol is None or vol < 1000:
        return False
    clean = [num for v in neighbors if (num := _finite_number(v)) is not None and num > 0]
    if len(clean) < MIN_NEIGHBORS:
        return False
    baseline = float(statistics.median(clean))
    if baseline <= 0 or vol / baseline < THOUSAND_SCALE_RATIO:
        return False
    scaled_ratio = (vol / 1000.0) / baseline
    return SCALED_PLAUSIBILITY_MIN <= scaled_ratio <= SCALED_PLAUSIBILITY_MAX


def normalize_mixed_volume_units(rows: list[dict[str, Any]], radius: int = 12) -> list[dict[str, Any]]:
    """Normalize isolated x1000 bars while preserving consistently high-volume stocks."""
    if len(rows) < MIN_NEIGHBORS + 1:
        return rows
    volumes = [row.get("volume") for row in rows]
    normalized: list[dict[str, Any]] = []
    for idx, row in enumerate(rows):
        left = volumes[max(0, idx - radius) : idx]
        right = volumes[idx + 1 : idx + radius + 1]
        item = dict(row)
        vol = _finite_number(item.get("volume"))
        if vol is not None and is_thousand_scale_volume_outlier(vol, [*left, *right]):
            item["volume"] = int(round(vol / 1000.0))
        normalized.append(item)
    return normalized


def _as_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return datetime.fromisoformat(str(value)[:10]).date()
    except Exception:
        return None


def _record_audit(db: Session, payload: dict[str, Any], *, check_type: str = "kline") -> None:
    audit_id = f"{datetime.now().strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:8]}"
    db.execute(
        text(
            """
            INSERT INTO data_quality_audit(
              audit_id, run_at, check_type, rows_checked, affected_count, fixed_count, details_json
            ) VALUES(
              :audit_id, :run_at, :check_type, :rows_checked, :affected_count, :fixed_count, :details_json
            )
            """
        ),
        {
            "audit_id": audit_id,
            "run_at": payload["run_at"],
            "check_type": str(check_type or "kline"),
            "rows_checked": int(payload.get("rows_checked") or 0),
            "affected_count": int(payload.get("affected_count") or 0),
            "fixed_count": int(payload.get("fixed_count") or 0),
            "details_json": json.dumps(
                _sanitize_json_finite(payload),
                ensure_ascii=False,
                default=str,
                allow_nan=False,
            ),
        },
    )


def audit_and_repair_kline_data(
    db: Session,
    *,
    fix: bool = True,
    lookback_days: int = 45,
) -> dict[str, Any]:
    """Audit recent all-market K-line data and repair high-confidence x1000 volumes."""
    latest_raw = db.execute(
        text(
            """
            SELECT MAX(date) FROM kline_technical
            WHERE open IS NOT NULL AND high IS NOT NULL AND low IS NOT NULL AND close IS NOT NULL
              AND open > 0 AND high > 0 AND low > 0 AND close > 0
              AND volume IS NOT NULL AND volume > 0
            """
        )
    ).scalar()
    if latest_raw is None:
        latest_raw = db.execute(text("SELECT MAX(date) FROM kline_technical")).scalar()
    latest = _as_date(latest_raw)
    run_at = datetime.now().isoformat(timespec="seconds")
    if latest is None:
        payload = {
            "run_at": run_at,
            "status": "empty_db",
            "fix_enabled": bool(fix),
            "lookback_days": int(lookback_days),
            "rows_checked": 0,
            "affected_count": 0,
            "fixed_count": 0,
            "volume_unit": "lots",
        }
        _record_audit(db, payload)
        db.commit()
        return payload

    cutoff = latest - timedelta(days=max(14, min(int(lookback_days), 3650)))
    rows = db.execute(
        text(
            """
            SELECT stock_id, date, open, high, low, close, volume
            FROM kline_technical
            WHERE date >= :cutoff
            ORDER BY stock_id, date
            """
        ),
        {"cutoff": cutoff.isoformat()},
    ).yield_per(5000)

    volume_suspects: list[dict[str, Any]] = []
    invalid_ohlc: list[dict[str, Any]] = []
    zero_volume_count = 0
    rows_checked = 0
    stocks_checked = 0

    def process_stock(stock_id: str, stock_rows: list[Any]) -> None:
        nonlocal zero_volume_count, rows_checked, stocks_checked
        if not stock_rows:
            return
        rows_checked += len(stock_rows)
        stocks_checked += 1
        volumes = [int(round(num)) if (num := _finite_number(row[6])) is not None else 0 for row in stock_rows]
        for idx, row in enumerate(stock_rows):
            row_date = str(row[1])[:10]
            volume = volumes[idx]
            if volume <= 0:
                zero_volume_count += 1
            neighbors = [
                *volumes[max(0, idx - 12) : idx],
                *volumes[idx + 1 : idx + 13],
            ]
            if is_thousand_scale_volume_outlier(volume, neighbors):
                volume_suspects.append(
                    {
                        "stock_id": stock_id,
                        "date": row_date,
                        "volume_before": volume,
                        "volume_after": int(round(volume / 1000.0)),
                        "neighbor_median": int(statistics.median([v for v in neighbors if v > 0])),
                        "reason": "isolated_x1000_share_lot_mismatch",
                    }
                )

            ohlc = [_finite_number(row[2]), _finite_number(row[3]), _finite_number(row[4]), _finite_number(row[5])]
            if any(v is None or v <= 0 for v in ohlc):
                invalid_ohlc.append({"stock_id": stock_id, "date": row_date, "reason": "missing_or_nonpositive"})
            else:
                o, h, lo, c = ohlc  # type: ignore[misc]
                if h < max(o, c, lo) or lo > min(o, c, h):
                    invalid_ohlc.append({"stock_id": stock_id, "date": row_date, "reason": "invalid_high_low_range"})

    current_stock_id = ""
    current_rows: list[Any] = []
    for row in rows:
        stock_id = str(row[0])
        if current_stock_id and stock_id != current_stock_id:
            process_stock(current_stock_id, current_rows)
            current_rows = []
        current_stock_id = stock_id
        current_rows.append(row)
    process_stock(current_stock_id, current_rows)

    fixed_count = 0
    if fix and volume_suspects:
        db.execute(
            text(
                """
                UPDATE kline_technical
                SET volume = :volume_after
                WHERE stock_id = :stock_id AND date = :date
                """
            ),
            [
                {
                    "stock_id": row["stock_id"],
                    "date": row["date"],
                    "volume_after": row["volume_after"],
                }
                for row in volume_suspects
            ],
        )
        fixed_count = len(volume_suspects)

    stale_rows = db.execute(
        text(
            """
            SELECT stock_id, MAX(date) AS latest_date
            FROM kline_technical
            WHERE open IS NOT NULL AND high IS NOT NULL AND low IS NOT NULL AND close IS NOT NULL
              AND open > 0 AND high > 0 AND low > 0 AND close > 0
              AND volume IS NOT NULL AND volume > 0
            GROUP BY stock_id
            HAVING MAX(date) < :latest
            ORDER BY latest_date, stock_id
            """
        ),
        {"latest": latest.isoformat()},
    ).fetchall()
    stale_sample = [{"stock_id": str(row[0]), "latest_date": str(row[1])[:10]} for row in stale_rows[:50]]

    payload = {
        "run_at": run_at,
        "status": "completed",
        "fix_enabled": bool(fix),
        "lookback_days": int(lookback_days),
        "latest_kline_date": latest.isoformat(),
        "volume_unit": "lots",
        "rows_checked": rows_checked,
        "stocks_checked": stocks_checked,
        "affected_count": len(volume_suspects) + len(invalid_ohlc),
        "fixed_count": fixed_count,
        "volume_scale_suspects": len(volume_suspects),
        "invalid_ohlc_count": len(invalid_ohlc),
        "zero_volume_count": zero_volume_count,
        "stale_stock_count": len(stale_rows),
        "volume_suspect_sample": volume_suspects[:100],
        "invalid_ohlc_sample": invalid_ohlc[:100],
        "stale_stock_sample": stale_sample,
        "method": "同股前後各 12 筆成交量中位數；僅修復大於基準 300 倍且除以 1000 後落在基準 0.1 至 10 倍的孤立值。",
    }
    _record_audit(db, payload)
    db.commit()
    return payload


def latest_kline_quality_audit(db: Session) -> dict[str, Any] | None:
    try:
        row = db.execute(
            text(
                """
                SELECT run_at, rows_checked, affected_count, fixed_count, details_json
                FROM data_quality_audit
                WHERE check_type = 'kline'
                ORDER BY run_at DESC
                LIMIT 1
                """
            )
        ).fetchone()
    except Exception:
        return None
    if not row:
        return None
    try:
        details = json.loads(row[4] or "{}")
    except Exception:
        details = {}
    return {
        **details,
        "run_at": str(row[0]),
        "rows_checked": int(row[1] or 0),
        "affected_count": int(row[2] or 0),
        "fixed_count": int(row[3] or 0),
    }


def _four_digit_stock_sql(db: Session, alias: str = "s") -> str:
    clause = FOUR_DIGIT_STOCK_SQL.replace("stock_id", f"{alias}.stock_id")
    if not is_postgres(db):
        clause = f"{clause} AND {alias}.stock_id GLOB '[0-9][0-9][0-9][0-9]'"
    return clause


def _valid_kline_sql(alias: str = "k") -> str:
    return (
        f"{alias}.open IS NOT NULL AND {alias}.high IS NOT NULL "
        f"AND {alias}.low IS NOT NULL AND {alias}.close IS NOT NULL "
        f"AND {alias}.volume IS NOT NULL "
        f"AND {alias}.open > 0 AND {alias}.high > 0 "
        f"AND {alias}.low > 0 AND {alias}.close > 0 AND {alias}.volume > 0"
    )


def _effective_session_kline_floor(db: Session, requested: int | None) -> int:
    if requested is not None:
        return max(1, int(requested))
    four_digit = _four_digit_stock_sql(db, "s")
    tradable = int(
        db.execute(
            text(f"SELECT COUNT(*) FROM stock_basic s WHERE {four_digit}")
        ).scalar()
        or 0
    )
    if tradable >= 200:
        return MAINFORCE_HISTORY_MIN_SESSION_KLINE_STOCKS
    if tradable >= 2:
        return max(2, math.ceil(tradable * 0.5))
    return 1


def audit_mainforce_history_coverage(
    db: Session,
    *,
    lookback_sessions: int = MAINFORCE_HISTORY_AUDIT_LOOKBACK_SESSIONS,
    min_coverage_ratio: float = MAINFORCE_HISTORY_MIN_COVERAGE_RATIO,
    severe_gap_ratio: float = MAINFORCE_HISTORY_SEVERE_GAP_RATIO,
    min_session_kline_stocks: int | None = None,
    min_mainforce_stocks: int | None = None,
    as_of: date | None = None,
    include_as_of: bool = True,
    record_audit: bool = False,
) -> dict[str, Any]:
    """Audit recent trading sessions for market-wide broker/mainforce coverage holes.

    Compares each recent trading session (derived from valid four-digit K-lines)
    against dynamic coverage floors rather than checking only the latest session.
    Read-only unless ``record_audit=True``.
    """
    run_at = datetime.now().isoformat(timespec="seconds")
    lookback = max(1, int(lookback_sessions or 1))
    ratio = max(0.01, min(1.0, float(min_coverage_ratio)))
    severe_ratio = max(0.01, min(ratio, float(severe_gap_ratio)))

    def _empty_payload(status: str, anchor: date | None, floor: int) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "run_at": run_at,
            "status": status,
            "ok": True,
            "as_of": anchor.isoformat() if anchor is not None else None,
            "include_as_of": bool(include_as_of),
            "lookback_sessions": lookback,
            "min_coverage_ratio": ratio,
            "severe_gap_ratio": severe_ratio,
            "min_session_kline_stocks": floor,
            "baseline_kline_median": None,
            "baseline_mainforce_median": None,
            "sessions_checked": 0,
            "complete_session_count": 0,
            "incomplete_session_count": 0,
            "severe_gap_session_count": 0,
            "incomplete_dates": [],
            "severe_gap_dates": [],
            "density_warning_dates": [],
            "worst_session": None,
            "incomplete_sessions": [],
            "sessions": [],
            "rows_checked": 0,
            "affected_count": 0,
            "fixed_count": 0,
        }
        if record_audit:
            _record_audit(db, payload, check_type="mainforce_history")
            db.commit()
        return payload

    if not table_columns(db, "stock_basic") or not table_columns(db, "kline_technical"):
        return _empty_payload("empty_db", _as_date(as_of) if as_of is not None else None, max(1, int(min_session_kline_stocks or 1)))

    four_digit = _four_digit_stock_sql(db, "s")
    valid_kline = _valid_kline_sql("k")
    session_kline_floor = _effective_session_kline_floor(db, min_session_kline_stocks)

    anchor = _as_date(as_of) if as_of is not None else None
    if anchor is None:
        latest_raw = db.execute(
            text(
                f"""
                SELECT k.date
                FROM kline_technical k
                JOIN stock_basic s ON s.stock_id = k.stock_id
                WHERE {four_digit}
                  AND {valid_kline}
                ORDER BY k.date DESC
                LIMIT 1
                """
            )
        ).scalar()
        anchor = _as_date(latest_raw)
    if anchor is None:
        return _empty_payload("empty_db", None, session_kline_floor)

    date_op = "<=" if include_as_of else "<"
    cutoff = anchor - timedelta(days=max(lookback * 3, 45))

    def _query_sessions(bounded: bool) -> list[Any]:
        cutoff_sql = "AND k.date >= :cutoff" if bounded else ""
        params: dict[str, Any] = {
            "anchor": anchor.isoformat(),
            "min_kline": session_kline_floor,
            "limit": lookback,
        }
        if bounded:
            params["cutoff"] = cutoff.isoformat()
        return db.execute(
            text(
                f"""
                SELECT k.date, COUNT(DISTINCT k.stock_id) AS kline_stocks
                FROM kline_technical k
                JOIN stock_basic s ON s.stock_id = k.stock_id
                WHERE k.date {date_op} :anchor
                  {cutoff_sql}
                  AND {four_digit}
                  AND {valid_kline}
                GROUP BY k.date
                HAVING COUNT(DISTINCT k.stock_id) >= :min_kline
                ORDER BY k.date DESC
                LIMIT :limit
                """
            ),
            params,
        ).fetchall()

    session_rows = _query_sessions(bounded=True)
    if len(session_rows) < lookback:
        session_rows = _query_sessions(bounded=False)

    ordered_sessions: list[tuple[str, int]] = []
    for raw_date, raw_count in session_rows:
        parsed = _as_date(raw_date)
        if parsed is None:
            continue
        ordered_sessions.append((parsed.isoformat(), int(raw_count or 0)))

    if not ordered_sessions:
        return _empty_payload("empty_sessions", anchor, session_kline_floor)

    session_dates = [d_iso for d_iso, _ in ordered_sessions]
    chip_cols = table_columns(db, "daily_chip")
    has_chip_table = bool(chip_cols)
    has_buy_sell = "buy" in chip_cols and "sell" in chip_cols
    meaningful_sql = (
        "SUM(CASE WHEN COALESCE(d.buy, 0) > 0 OR COALESCE(d.sell, 0) > 0 THEN 1 ELSE 0 END)"
        if has_buy_sell
        else "COUNT(*)"
    )

    chip_stats_by_date: dict[str, dict[str, int]] = {}
    if has_chip_table:
        for idx in range(0, len(session_dates), 400):
            chunk = session_dates[idx : idx + 400]
            placeholders = ",".join(f":d{n}" for n in range(len(chunk)))
            params: dict[str, Any] = {
                "default_floor": MAINFORCE_HISTORY_DEFAULT_ROW_FLOOR,
                **{f"d{n}": value for n, value in enumerate(chunk)},
            }
            rows = db.execute(
                text(
                    f"""
                    SELECT
                      per_stock.date,
                      COUNT(*) AS any_rows_stocks,
                      COALESCE(SUM(CASE WHEN per_stock.meaningful_rows >= 1 THEN 1 ELSE 0 END), 0) AS mainforce_stocks,
                      COALESCE(SUM(CASE WHEN per_stock.meaningful_rows >= per_stock.req_n THEN 1 ELSE 0 END), 0) AS trusted_mainforce_stocks,
                      COALESCE(SUM(CASE WHEN per_stock.meaningful_rows >= 1 AND per_stock.meaningful_rows < per_stock.req_n THEN 1 ELSE 0 END), 0) AS low_density_stocks,
                      COALESCE(SUM(per_stock.total_rows), 0) AS mainforce_rows
                    FROM (
                      SELECT
                        d.date AS date,
                        d.stock_id AS stock_id,
                        COUNT(*) AS total_rows,
                        {meaningful_sql} AS meaningful_rows,
                        CASE
                          WHEN k.volume >= :default_floor THEN :default_floor
                          WHEN CAST(k.volume AS INTEGER) >= 1 THEN CAST(k.volume AS INTEGER)
                          ELSE 1
                        END AS req_n
                      FROM daily_chip d
                      JOIN kline_technical k ON k.stock_id = d.stock_id AND k.date = d.date
                      JOIN stock_basic s ON s.stock_id = d.stock_id
                      WHERE d.date IN ({placeholders})
                        AND {four_digit}
                        AND {valid_kline}
                      GROUP BY d.date, d.stock_id, k.volume
                    ) per_stock
                    GROUP BY per_stock.date
                    """
                ),
                params,
            ).fetchall()
            for row in rows:
                parsed = _as_date(row[0])
                if parsed is None:
                    continue
                chip_stats_by_date[parsed.isoformat()] = {
                    "any_rows_stocks": int(row[1] or 0),
                    "mainforce_stocks": int(row[2] or 0),
                    "trusted_mainforce_stocks": int(row[3] or 0),
                    "low_density_stocks": int(row[4] or 0),
                    "mainforce_rows": int(row[5] or 0),
                }

    kline_counts = [k_n for _, k_n in ordered_sessions if k_n > 0]
    baseline_kline_median = (
        float(statistics.median(kline_counts)) if kline_counts else None
    )
    # Compute the reference median from sessions with at least 50% coverage so
    # multiple gap sessions cannot drag down the baseline and hide themselves.
    healthy_reference_counts = [
        chip_stats_by_date.get(d_iso, {}).get("mainforce_stocks", 0)
        for d_iso, k_n in ordered_sessions
        if k_n > 0 and chip_stats_by_date.get(d_iso, {}).get("mainforce_stocks", 0) >= math.ceil(k_n * 0.50)
    ]
    baseline_mainforce_median = (
        float(statistics.median(healthy_reference_counts))
        if healthy_reference_counts
        else None
    )

    sessions: list[dict[str, Any]] = []
    incomplete_sessions: list[dict[str, Any]] = []
    severe_gap_sessions: list[dict[str, Any]] = []
    density_warning_dates: list[str] = []

    for d_iso, k_n in ordered_sessions:
        stats = chip_stats_by_date.get(d_iso, {})
        mf_n = int(stats.get("mainforce_stocks") or 0)
        trusted_n = int(stats.get("trusted_mainforce_stocks") or 0)
        low_density_n = int(stats.get("low_density_stocks") or 0)
        rows_n = int(stats.get("mainforce_rows") or 0)
        dynamic_floor = math.ceil(k_n * ratio)
        if min_mainforce_stocks is not None:
            required_n = max(int(min_mainforce_stocks), dynamic_floor)
        else:
            required_n = max(1, dynamic_floor)

        raw_cov_ratio = (mf_n / k_n) if k_n > 0 else 0.0
        cov_ratio = round(raw_cov_ratio, 4)
        trusted_ratio = round(trusted_n / k_n, 4) if k_n > 0 else 0.0
        missing_n = max(0, k_n - mf_n)
        is_incomplete = mf_n < required_n
        is_severe_gap = is_incomplete and raw_cov_ratio < severe_ratio
        session_status = (
            "severe_gap" if is_severe_gap else ("incomplete" if is_incomplete else "ok")
        )
        density_warning = trusted_n < required_n

        entry = {
            "date": d_iso,
            "kline_stocks": k_n,
            "mainforce_stocks": mf_n,
            "trusted_mainforce_stocks": trusted_n,
            "low_density_stocks": low_density_n,
            "missing_stocks": missing_n,
            "mainforce_rows": rows_n,
            "required_stocks": required_n,
            "coverage_ratio": cov_ratio,
            "trusted_coverage_ratio": trusted_ratio,
            "status": session_status,
            "density_warning": density_warning,
        }
        sessions.append(entry)
        if is_incomplete:
            incomplete_sessions.append(entry)
        if is_severe_gap:
            severe_gap_sessions.append(entry)
        if density_warning:
            density_warning_dates.append(d_iso)

    worst_session = (
        min(incomplete_sessions, key=lambda item: (item["coverage_ratio"], item["date"]))
        if incomplete_sessions
        else None
    )
    overall_status = (
        "severe_gap"
        if severe_gap_sessions
        else ("incomplete" if incomplete_sessions else "ok")
    )
    payload = {
        "run_at": run_at,
        "status": overall_status,
        "ok": len(incomplete_sessions) == 0,
        "as_of": anchor.isoformat(),
        "include_as_of": bool(include_as_of),
        "lookback_sessions": lookback,
        "min_coverage_ratio": ratio,
        "severe_gap_ratio": severe_ratio,
        "min_session_kline_stocks": session_kline_floor,
        "baseline_kline_median": baseline_kline_median,
        "baseline_mainforce_median": baseline_mainforce_median,
        "sessions_checked": len(sessions),
        "complete_session_count": len(sessions) - len(incomplete_sessions),
        "incomplete_session_count": len(incomplete_sessions),
        "severe_gap_session_count": len(severe_gap_sessions),
        "incomplete_dates": [item["date"] for item in incomplete_sessions],
        "severe_gap_dates": [item["date"] for item in severe_gap_sessions],
        "density_warning_dates": density_warning_dates,
        "worst_session": worst_session,
        "incomplete_sessions": incomplete_sessions,
        "sessions": sessions,
        "rows_checked": len(sessions),
        "affected_count": len(incomplete_sessions),
        "fixed_count": 0,
    }
    if record_audit:
        _record_audit(db, payload, check_type="mainforce_history")
        db.commit()
    return payload


def latest_mainforce_history_audit(db: Session) -> dict[str, Any] | None:
    try:
        row = db.execute(
            text(
                """
                SELECT run_at, rows_checked, affected_count, fixed_count, details_json
                FROM data_quality_audit
                WHERE check_type = 'mainforce_history'
                ORDER BY run_at DESC
                LIMIT 1
                """
            )
        ).fetchone()
    except Exception:
        return None
    if not row:
        return None
    try:
        details = json.loads(row[4] or "{}")
    except Exception:
        details = {}
    return {
        **details,
        "run_at": str(row[0]),
        "rows_checked": int(row[1] or 0),
        "affected_count": int(row[2] or 0),
        "fixed_count": int(row[3] or 0),
    }


_RAW_INDUSTRY_REASON_RE = re.compile(r"改用\d{1,2}前瞻PE")


def audit_valuation_data(
    db: Session,
    *,
    as_of: date | None = None,
    record_audit: bool = False,
) -> dict[str, Any]:
    """Read-only valuation data-quality audit (safe under PRAGMA query_only=ON unless record_audit=True)."""
    run_at = datetime.now().isoformat(timespec="seconds")
    anchor = _as_date(as_of) if as_of is not None else None

    basic_cols = table_columns(db, "stock_basic")
    kline_cols = table_columns(db, "kline_technical")
    eps_cols = table_columns(db, "quarterly_eps")
    rev_cols = table_columns(db, "monthly_revenue")
    mpe_cols = table_columns(db, "monthly_pe")
    dmv_cols = table_columns(db, "daily_market_valuation")
    snap_cols = table_columns(db, "valuation_snapshot")
    cap_cols = table_columns(db, "stock_capital_snapshot")

    tradable_sids: set[str] = set()
    if basic_cols:
        four_digit = _four_digit_stock_sql(db, "s")
        s_rows = db.execute(
            text(
                f"""
                SELECT s.stock_id
                FROM stock_basic s
                WHERE {four_digit} AND s.stock_id NOT LIKE '91%'
                """
            )
        ).fetchall()
        tradable_sids = {str(r[0]).strip() for r in s_rows if r and r[0]}

    if anchor is None and kline_cols:
        k_filter = _valid_kline_sql("k") if {"open", "high", "low", "close", "volume"} <= kline_cols else "k.close IS NOT NULL AND k.close > 0"
        latest_k = db.execute(
            text(f"SELECT MAX(k.date) FROM kline_technical k WHERE {k_filter}")
        ).scalar()
        anchor = _as_date(latest_k)

    # 1. quarterly_eps integrity
    eps_rows_total = 0
    eps_source_counts: dict[str, int] = {}
    pe_implied_row_count = 0
    pe_implied_sids: set[str] = set()
    real_quarters_by_sid: dict[str, dict[tuple[int, int], float]] = {}
    cumulative_eps_spikes: list[dict[str, Any]] = []
    all_eps_sids: set[str] = set()

    if eps_cols:
        src_expr = "source" if "source" in eps_cols else "NULL"
        yr_expr = "year" if "year" in eps_cols else "NULL"
        q_expr = "quarter" if "quarter" in eps_cols else "NULL"
        eps_rows = db.execute(
            text(
                f"""
                SELECT stock_id, date, eps_basic, {src_expr}, {yr_expr}, {q_expr}
                FROM quarterly_eps
                ORDER BY stock_id, date
                """
            )
        ).fetchall()
        eps_rows_total = len(eps_rows)
        for row in eps_rows:
            if not row or not row[0]:
                continue
            sid = str(row[0]).strip()
            all_eps_sids.add(sid)
            src = str(row[3] or "unknown").strip() or "unknown"
            eps_source_counts[src] = eps_source_counts.get(src, 0) + 1
            if src.lower() == "pe_implied":
                pe_implied_row_count += 1
                pe_implied_sids.add(sid)
                continue
            eps_val = _finite_number(row[2])
            d_obj = _as_date(row[1])
            if eps_val is None:
                if row[2] is not None:
                    cumulative_eps_spikes.append(
                        {"stock_id": sid, "date": str(row[1])[:10], "reason": "non_finite_eps"}
                    )
                continue
            if abs(eps_val) > 500.0:
                cumulative_eps_spikes.append(
                    {"stock_id": sid, "date": str(row[1])[:10], "eps": eps_val, "reason": "extreme_eps_outlier"}
                )
            y_val: int | None = None
            q_val: int | None = None
            if (
                row[4] is not None
                and row[5] is not None
                and not isinstance(row[4], bool)
                and not isinstance(row[5], bool)
            ):
                try:
                    y_cand = int(row[4])
                    q_cand = int(row[5])
                    if 1900 <= y_cand <= 2200 and 1 <= q_cand <= 4:
                        y_val, q_val = y_cand, q_cand
                except (TypeError, ValueError, OverflowError):
                    y_val = None
                    q_val = None
            if (y_val is None or q_val is None) and d_obj is not None:
                y_val = d_obj.year
                q_val = (d_obj.month - 1) // 3 + 1
            if y_val is not None and q_val is not None and 1 <= q_val <= 4:
                real_quarters_by_sid.setdefault(sid, {})[(y_val, q_val)] = eps_val

    eps_stocks_total = len(all_eps_sids)
    target_universe = tradable_sids if tradable_sids else set(real_quarters_by_sid) | pe_implied_sids
    under_4q_stock_count = sum(1 for sid in target_universe if len(real_quarters_by_sid.get(sid, {})) < 4)
    shallow_eps_stock_count = sum(1 for sid in target_universe if len(real_quarters_by_sid.get(sid, {})) < 16)

    eps_quarter_gap_sample: list[dict[str, Any]] = []
    eps_quarter_gap_stock_count = 0
    for sid, qmap in sorted(real_quarters_by_sid.items()):
        if len(qmap) >= 4:
            q_indices = sorted(y * 4 + (q - 1) for y, q in qmap)
            latest_q_idx = q_indices[-1]
            expected = {latest_q_idx - 3, latest_q_idx - 2, latest_q_idx - 1, latest_q_idx}
            if not expected.issubset(set(q_indices)):
                eps_quarter_gap_stock_count += 1
                if len(eps_quarter_gap_sample) < 50:
                    eps_quarter_gap_sample.append(
                        {
                            "stock_id": sid,
                            "latest_quarter": f"{latest_q_idx // 4}Q{(latest_q_idx % 4) + 1}",
                            "quarters_count": len(qmap),
                        }
                    )
        by_year: dict[int, dict[int, float]] = {}
        for (y, q), val in qmap.items():
            by_year.setdefault(y, {})[q] = val
        for y, y_qs in sorted(by_year.items()):
            for q in (2, 3, 4):
                if q not in y_qs:
                    continue
                if not all(pq in y_qs for pq in range(1, q)):
                    continue
                prior_vals = [y_qs[pq] for pq in range(1, q)]
                prior_sum = sum(prior_vals)
                prior_max = max(prior_vals)
                cur_val = y_qs[q]
                if (
                    math.isfinite(prior_sum)
                    and math.isfinite(prior_max)
                    and math.isfinite(cur_val)
                    and prior_sum >= 0.5
                    and cur_val > 1.0
                    and cur_val >= 0.9 * prior_sum
                    and cur_val >= 2.5 * max(prior_max, 0.01)
                ):
                    cumulative_eps_spikes.append(
                        {
                            "stock_id": sid,
                            "year": y,
                            "quarter": q,
                            "eps": round(cur_val, 4),
                            "prior_sum": round(prior_sum, 4),
                            "reason": "suspected_unsubtracted_cumulative_ytd",
                        }
                    )

    # 2. monthly_revenue integrity
    revenue_rows_total = 0
    revenue_stocks_total = 0
    revenue_latest_date: str | None = None
    revenue_null_yoy_recent_3m_stocks = 0
    revenue_gap_stock_count = 0
    if rev_cols:
        ry_expr = "revenue_year" if "revenue_year" in rev_cols else "NULL"
        rm_expr = "revenue_month" if "revenue_month" in rev_cols else "NULL"
        yoy_expr = "yoy_pct" if "yoy_pct" in rev_cols else "NULL"
        rev_rows = db.execute(
            text(
                f"""
                SELECT stock_id, date, {ry_expr}, {rm_expr}, {yoy_expr}
                FROM monthly_revenue
                ORDER BY stock_id, date
                """
            )
        ).fetchall()
        revenue_rows_total = len(rev_rows)
        rev_by_sid: dict[str, dict[int, float | None]] = {}
        max_rev_date: str | None = None
        for row in rev_rows:
            if not row or not row[0]:
                continue
            sid = str(row[0]).strip()
            d_obj = _as_date(row[1])
            if d_obj is None:
                continue
            d_iso = d_obj.isoformat()
            if max_rev_date is None or d_iso > max_rev_date:
                max_rev_date = d_iso
            y_val: int | None = None
            m_val: int | None = None
            if (
                row[2] is not None
                and row[3] is not None
                and not isinstance(row[2], bool)
                and not isinstance(row[3], bool)
            ):
                try:
                    y_cand = int(row[2])
                    m_cand = int(row[3])
                    if 1900 <= y_cand <= 2200 and 1 <= m_cand <= 12:
                        y_val, m_val = y_cand, m_cand
                except (TypeError, ValueError, OverflowError):
                    y_val = None
                    m_val = None
            if y_val is None or m_val is None:
                y_val, m_val = d_obj.year, d_obj.month
            ym_idx = y_val * 12 + (m_val - 1)
            rev_by_sid.setdefault(sid, {})[ym_idx] = _finite_number(row[4])
        revenue_stocks_total = len(rev_by_sid)
        revenue_latest_date = max_rev_date
        for sid, ym_map in rev_by_sid.items():
            ordered_yms = sorted(ym_map.keys())
            if len(ordered_yms) >= 13:
                recent3 = ordered_yms[-3:]
                if any(ym_map[idx] is None for idx in recent3):
                    revenue_null_yoy_recent_3m_stocks += 1
            if len(ordered_yms) >= 12:
                latest_ym = ordered_yms[-1]
                expected_12 = {latest_ym - off for off in range(12)}
                if not expected_12.issubset(set(ordered_yms)):
                    revenue_gap_stock_count += 1

    # 3. monthly_pe & >35% raw K-line split discontinuity
    monthly_pe_rows_total = 0
    monthly_pe_valid_stocks = 0
    monthly_pe_ge_20m_stocks = 0
    monthly_pe_outlier_rows = 0
    if mpe_cols:
        mpe_stats = db.execute(
            text(
                """
                SELECT
                  COUNT(*) AS total_rows,
                  SUM(CASE WHEN pe IS NOT NULL AND (pe <= 0 OR pe >= 200) THEN 1 ELSE 0 END) AS outlier_rows
                FROM monthly_pe
                """
            )
        ).fetchone()
        if mpe_stats:
            monthly_pe_rows_total = int(mpe_stats[0] or 0)
            monthly_pe_outlier_rows = int(mpe_stats[1] or 0)
        mpe_cov = db.execute(
            text(
                """
                SELECT stock_id, COUNT(*) AS valid_n
                FROM monthly_pe
                WHERE pe IS NOT NULL AND pe > 0 AND pe < 200
                GROUP BY stock_id
                """
            )
        ).fetchall()
        monthly_pe_valid_stocks = len(mpe_cov)
        monthly_pe_ge_20m_stocks = sum(1 for r in mpe_cov if int(r[1] or 0) >= 20)

    split_discontinuity_sample: list[dict[str, Any]] = []
    split_discontinuity_stock_count = 0
    if kline_cols and anchor is not None:
        sd_iso = (anchor - timedelta(days=365 * 5 + 60)).isoformat()
        ed_iso = anchor.isoformat()
        finite_k_sql = "AND k.close < 9e999" if not is_postgres(db) else ""
        finite_ord_sql = "AND prev_close < 9e999 AND close < 9e999" if not is_postgres(db) else ""
        k_valid = (
            _valid_kline_sql("k")
            if {"open", "high", "low", "close", "volume"} <= kline_cols
            else "k.close IS NOT NULL AND k.close > 0"
        )
        four_digit_k = _four_digit_stock_sql(db, "k")
        jump_rows = db.execute(
            text(
                f"""
                WITH ordered AS (
                  SELECT k.stock_id, k.date, k.close,
                         LAG(k.close) OVER (PARTITION BY k.stock_id ORDER BY k.date) AS prev_close
                  FROM kline_technical k
                  WHERE k.date >= :sd AND k.date <= :ed
                    AND {four_digit_k}
                    AND k.stock_id NOT LIKE '91%'
                    AND {k_valid}
                    AND k.close > 0 {finite_k_sql}
                )
                SELECT stock_id, MAX(date) AS last_jump_date,
                       MAX(ABS((CAST(close AS REAL) - CAST(prev_close AS REAL)) / CAST(prev_close AS REAL))) AS max_abs_jump
                FROM ordered
                WHERE prev_close IS NOT NULL AND prev_close > 0 {finite_ord_sql}
                  AND ABS((CAST(close AS REAL) - CAST(prev_close AS REAL)) / CAST(prev_close AS REAL)) > 0.35
                GROUP BY stock_id
                ORDER BY stock_id
                """
            ),
            {"sd": sd_iso, "ed": ed_iso},
        ).fetchall()
        split_discontinuity_stock_count = len(jump_rows)
        for row in jump_rows[:50]:
            jump_num = _finite_number(row[2])
            jump_pct_raw = (jump_num * 100.0) if jump_num is not None else None
            jump_pct = (
                round(jump_pct_raw, 2)
                if (jump_pct_raw is not None and math.isfinite(jump_pct_raw))
                else None
            )
            split_discontinuity_sample.append(
                {
                    "stock_id": str(row[0]),
                    "last_jump_date": str(row[1])[:10],
                    "max_abs_jump_pct": jump_pct,
                }
            )

    # 4. daily_market_valuation coverage & official-PE divergence
    market_valuation_rows_total = 0
    market_valuation_stocks_total = 0
    market_valuation_latest_date: str | None = None
    pb_covered_stocks = 0
    yield_covered_stocks = 0
    official_pe_covered_stocks = 0
    latest_official_pe_by_sid: dict[str, float] = {}
    if dmv_cols and {"date", "stock_id"} <= dmv_cols:
        dmv_date_filter = "AND date <= :ed" if anchor is not None else ""
        dmv_params: dict[str, Any] = {"ed": anchor.isoformat()} if anchor is not None else {}
        dmv_tot = db.execute(
            text(f"SELECT COUNT(*), MAX(date) FROM daily_market_valuation WHERE 1=1 {dmv_date_filter}"),
            dmv_params,
        ).fetchone()
        if dmv_tot:
            market_valuation_rows_total = int(dmv_tot[0] or 0)
            market_valuation_latest_date = str(dmv_tot[1])[:10] if dmv_tot[1] else None
        dmv_latest_rows = db.execute(
            text(
                f"""
                SELECT d.stock_id, d.official_pe, d.pb_ratio, d.dividend_yield
                FROM daily_market_valuation d
                JOIN (
                  SELECT stock_id, MAX(date) AS max_date
                  FROM daily_market_valuation
                  WHERE 1=1 {dmv_date_filter}
                  GROUP BY stock_id
                ) latest ON latest.stock_id = d.stock_id AND latest.max_date = d.date
                """
            ),
            dmv_params,
        ).fetchall()
        market_valuation_stocks_total = len(dmv_latest_rows)
        for row in dmv_latest_rows:
            if not row or not row[0]:
                continue
            sid = str(row[0]).strip()
            ope = _finite_number(row[1])
            pb = _finite_number(row[2])
            yld = _finite_number(row[3])
            if ope is not None and ope > 0:
                official_pe_covered_stocks += 1
                latest_official_pe_by_sid[sid] = ope
            if pb is not None and pb > 0:
                pb_covered_stocks += 1
            if yld is not None and yld >= 0:
                yield_covered_stocks += 1

    # 5. valuation_snapshot & stock_capital_snapshot integrity
    snapshot_stocks_total = 0
    snapshot_as_of: str | None = None
    snapshot_status_counts: dict[str, int] = {}
    invalid_price_bounds_count = 0
    invalid_price_bounds_sample: list[dict[str, Any]] = []
    raw_industry_code_reason_count = 0
    official_pe_divergence_count = 0
    official_pe_divergence_sample: list[dict[str, Any]] = []

    if snap_cols and "stock_id" in snap_cols:
        reason_expr = "status_reason" if "status_reason" in snap_cols else "NULL"
        snap_rows = db.execute(
            text(
                f"""
                SELECT stock_id, as_of, status, current_close, ttm_eps,
                       price_b1, price_b2, price_b3, price_b4, price_b5, {reason_expr}
                FROM valuation_snapshot
                ORDER BY stock_id
                """
            )
        ).fetchall()
        snapshot_stocks_total = len(snap_rows)
        for row in snap_rows:
            sid = str(row[0] or "").strip()
            as_of_s = str(row[1])[:10] if row[1] else None
            if as_of_s and (snapshot_as_of is None or as_of_s > snapshot_as_of):
                snapshot_as_of = as_of_s
            st = str(row[2] or "unknown")
            snapshot_status_counts[st] = snapshot_status_counts.get(st, 0) + 1
            if st.startswith("ok_"):
                bounds = [_finite_number(row[i]) for i in range(5, 10)]
                if any(b is None or b <= 0.0 for b in bounds) or not all(
                    bounds[i] < bounds[i + 1] for i in range(4)  # type: ignore[operator]
                ):
                    invalid_price_bounds_count += 1
                    if len(invalid_price_bounds_sample) < 50:
                        invalid_price_bounds_sample.append(
                            {"stock_id": sid, "status": st, "price_bounds": bounds}
                        )
            reason_text = str(row[10] or "")
            if reason_text and _RAW_INDUSTRY_REASON_RE.search(reason_text):
                raw_industry_code_reason_count += 1
            close_v = _finite_number(row[3])
            ttm_v = _finite_number(row[4])
            off_pe = latest_official_pe_by_sid.get(sid)
            if (
                close_v is not None
                and close_v > 0
                and ttm_v is not None
                and ttm_v > 0
                and off_pe is not None
                and 0 < off_pe < 200
            ):
                comp_pe = close_v / ttm_v
                if math.isfinite(comp_pe) and 0 < comp_pe < 200:
                    rel_diff = abs(comp_pe - off_pe) / off_pe
                    if rel_diff > 0.30:
                        official_pe_divergence_count += 1
                        if len(official_pe_divergence_sample) < 50:
                            rel_pct = (rel_diff * 100.0) if math.isfinite(rel_diff) else None
                            official_pe_divergence_sample.append(
                                {
                                    "stock_id": sid,
                                    "computed_ttm_pe": round(comp_pe, 2),
                                    "official_pe": round(off_pe, 2),
                                    "relative_diff_pct": (
                                        round(rel_pct, 2)
                                        if (rel_pct is not None and math.isfinite(rel_pct))
                                        else None
                                    ),
                                }
                            )

    tdr_in_capital_snapshot_count = 0
    if cap_cols and "stock_id" in cap_cols:
        tdr_in_capital_snapshot_count = int(
            db.execute(
                text(
                    """
                    SELECT COUNT(*)
                    FROM stock_capital_snapshot
                    WHERE stock_id LIKE '91%' OR length(stock_id) != 4
                    """
                )
            ).scalar()
            or 0
        )

    is_empty = len(tradable_sids) == 0 and eps_rows_total == 0 and snapshot_stocks_total == 0
    affected_count = (
        len(pe_implied_sids)
        + len(cumulative_eps_spikes)
        + invalid_price_bounds_count
        + tdr_in_capital_snapshot_count
        + official_pe_divergence_count
    )
    has_warnings = (
        eps_quarter_gap_stock_count > 0
        or revenue_gap_stock_count > 0
        or revenue_null_yoy_recent_3m_stocks > 0
        or raw_industry_code_reason_count > 0
        or monthly_pe_outlier_rows > 0
    )
    if is_empty:
        status = "empty_db"
    elif affected_count > 0:
        status = "degraded"
    elif has_warnings:
        status = "warning"
    else:
        status = "ok"

    rows_checked = eps_rows_total + revenue_rows_total + monthly_pe_rows_total + snapshot_stocks_total
    payload: dict[str, Any] = {
        "run_at": run_at,
        "as_of": anchor.isoformat() if anchor is not None else snapshot_as_of,
        "status": status,
        "ok": affected_count == 0,
        "rows_checked": rows_checked,
        "affected_count": affected_count,
        "fixed_count": 0,
        "tradable_stocks": len(tradable_sids),
        "eps_rows_total": eps_rows_total,
        "eps_stocks_total": eps_stocks_total,
        "eps_source_counts": eps_source_counts,
        "pe_implied_row_count": pe_implied_row_count,
        "pe_implied_stock_count": len(pe_implied_sids),
        "pe_implied_sample": sorted(pe_implied_sids)[:50],
        "under_4q_stock_count": under_4q_stock_count,
        "shallow_eps_stock_count": shallow_eps_stock_count,
        "eps_quarter_gap_stock_count": eps_quarter_gap_stock_count,
        "eps_quarter_gap_sample": eps_quarter_gap_sample,
        "cumulative_eps_spike_count": len(cumulative_eps_spikes),
        "cumulative_eps_spike_sample": cumulative_eps_spikes[:50],
        "revenue_rows_total": revenue_rows_total,
        "revenue_stocks_total": revenue_stocks_total,
        "revenue_latest_date": revenue_latest_date,
        "revenue_null_yoy_recent_3m_stocks": revenue_null_yoy_recent_3m_stocks,
        "revenue_gap_stock_count": revenue_gap_stock_count,
        "monthly_pe_rows_total": monthly_pe_rows_total,
        "monthly_pe_valid_stocks": monthly_pe_valid_stocks,
        "monthly_pe_ge_20m_stocks": monthly_pe_ge_20m_stocks,
        "monthly_pe_outlier_rows": monthly_pe_outlier_rows,
        "split_discontinuity_stock_count": split_discontinuity_stock_count,
        "split_discontinuity_sample": split_discontinuity_sample,
        "market_valuation_rows_total": market_valuation_rows_total,
        "market_valuation_stocks_total": market_valuation_stocks_total,
        "market_valuation_latest_date": market_valuation_latest_date,
        "pb_covered_stocks": pb_covered_stocks,
        "yield_covered_stocks": yield_covered_stocks,
        "official_pe_covered_stocks": official_pe_covered_stocks,
        "official_pe_divergence_count": official_pe_divergence_count,
        "official_pe_divergence_sample": official_pe_divergence_sample,
        "snapshot_stocks_total": snapshot_stocks_total,
        "snapshot_as_of": snapshot_as_of,
        "snapshot_status_counts": snapshot_status_counts,
        "invalid_price_bounds_count": invalid_price_bounds_count,
        "invalid_price_bounds_sample": invalid_price_bounds_sample,
        "raw_industry_code_reason_count": raw_industry_code_reason_count,
        "tdr_in_capital_snapshot_count": tdr_in_capital_snapshot_count,
    }
    payload = _sanitize_json_finite(payload)
    if record_audit and table_columns(db, "data_quality_audit"):
        _record_audit(db, payload, check_type="valuation")
        db.commit()
    return payload


def latest_valuation_quality_audit(db: Session) -> dict[str, Any] | None:
    try:
        row = db.execute(
            text(
                """
                SELECT run_at, rows_checked, affected_count, fixed_count, details_json
                FROM data_quality_audit
                WHERE check_type = 'valuation'
                ORDER BY run_at DESC
                LIMIT 1
                """
            )
        ).fetchone()
    except Exception:
        return None
    if not row:
        return None
    try:
        details = json.loads(row[4] or "{}")
    except Exception:
        details = {}
    return {
        **details,
        "run_at": str(row[0]),
        "rows_checked": int(row[1] or 0),
        "affected_count": int(row[2] or 0),
        "fixed_count": int(row[3] or 0),
    }
