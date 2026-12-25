from __future__ import annotations

import json
import math
import statistics
import uuid
from datetime import date, datetime, timedelta
from typing import Any, Iterable

from sqlalchemy import text
from sqlalchemy.orm import Session


MIN_NEIGHBORS = 5
THOUSAND_SCALE_RATIO = 300.0
SCALED_PLAUSIBILITY_MIN = 0.10
SCALED_PLAUSIBILITY_MAX = 10.0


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


def _record_audit(db: Session, payload: dict[str, Any]) -> None:
    audit_id = f"{datetime.now().strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:8]}"
    db.execute(
        text(
            """
            INSERT INTO data_quality_audit(
              audit_id, run_at, check_type, rows_checked, affected_count, fixed_count, details_json
            ) VALUES(
              :audit_id, :run_at, 'kline', :rows_checked, :affected_count, :fixed_count, :details_json
            )
            """
        ),
        {
            "audit_id": audit_id,
            "run_at": payload["run_at"],
            "rows_checked": payload["rows_checked"],
            "affected_count": payload["affected_count"],
            "fixed_count": payload["fixed_count"],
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
