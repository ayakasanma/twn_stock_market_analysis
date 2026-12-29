from __future__ import annotations

import json
import math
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
    if value is None:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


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
            "details_json": json.dumps(payload, ensure_ascii=False, default=str),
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
