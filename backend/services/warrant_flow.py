from __future__ import annotations

from datetime import date, datetime
from typing import Any

import requests
from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.services.bulk_write import upsert_many


TWSE_WARRANT_URL = "https://openapi.twse.com.tw/v1/opendata/t187ap42_L"
TPEX_WARRANT_URL = "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap42_O"
_HEADERS = {"User-Agent": "Mozilla/5.0 stock-analysis-data-loader"}

_UPSERT_SQL = """
INSERT INTO warrant_flow_snapshot(
  date, stock_id, call_amount, put_amount, call_volume, put_volume,
  active_call_count, active_put_count, total_warrant_count, updated_at
)
VALUES(
  :date, :stock_id, :call_amount, :put_amount, :call_volume, :put_volume,
  :active_call_count, :active_put_count, :total_warrant_count, :updated_at
)
ON CONFLICT(date, stock_id) DO UPDATE SET
  call_amount=excluded.call_amount,
  put_amount=excluded.put_amount,
  call_volume=excluded.call_volume,
  put_volume=excluded.put_volume,
  active_call_count=excluded.active_call_count,
  active_put_count=excluded.active_put_count,
  total_warrant_count=excluded.total_warrant_count,
  updated_at=excluded.updated_at
"""


def _number(value: Any) -> float:
    try:
        return float(str(value or "0").replace(",", "").strip() or 0)
    except Exception:
        return 0.0


def _roc_date(value: Any) -> str | None:
    raw = str(value or "").strip()
    if not (raw.isdigit() and len(raw) == 7):
        return None
    try:
        return date(int(raw[:3]) + 1911, int(raw[3:5]), int(raw[5:7])).isoformat()
    except Exception:
        return None


def _fetch(url: str) -> list[dict[str, Any]]:
    response = requests.get(url, headers=_HEADERS, timeout=60)
    response.raise_for_status()
    payload = response.json()
    return payload if isinstance(payload, list) else []


def _stock_name_index(db: Session) -> dict[str, list[tuple[str, str]]]:
    rows = db.execute(
        text(
            """
            SELECT stock_id, name FROM stock_basic
            WHERE LENGTH(stock_id)=4 AND stock_id GLOB '[0-9][0-9][0-9][0-9]'
              AND name IS NOT NULL AND TRIM(name) <> ''
            """
        )
    ).fetchall()
    # Longest match first prevents short issuer names from swallowing a longer one.
    index: dict[str, list[tuple[str, str]]] = {}
    for row in rows:
        name = str(row[1]).strip()
        index.setdefault(name[:1], []).append((name, str(row[0])))
    for values in index.values():
        values.sort(key=lambda item: len(item[0]), reverse=True)
    return index


def _underlying_stock_id(warrant_name: str, names: dict[str, list[tuple[str, str]]]) -> str | None:
    raw = str(warrant_name or "").strip()
    for name, stock_id in names.get(raw[:1], []):
        if raw.startswith(name):
            return stock_id
    return None


def refresh_warrant_flows(db: Session) -> dict[str, Any]:
    """Store one compact call/put aggregate per underlying stock and date."""
    names = _stock_name_index(db)
    now = datetime.now().isoformat(timespec="seconds")
    aggregate: dict[tuple[str, str], dict[str, Any]] = {}
    source_results: dict[str, Any] = {}
    for market, url in (("twse", TWSE_WARRANT_URL), ("tpex", TPEX_WARRANT_URL)):
        try:
            source_rows = _fetch(url)
            source_results[market] = {"rows": len(source_rows)}
        except Exception as exc:
            source_results[market] = {"status": "failed", "error": str(exc)[:240]}
            continue
        for row in source_rows:
            warrant_name = str(row.get("權證名稱") or "").strip()
            stock_id = _underlying_stock_id(warrant_name, names)
            snapshot_date = _roc_date(row.get("交易日期") or row.get("Date") or row.get("出表日期"))
            if not stock_id or not snapshot_date:
                continue
            amount = _number(row.get("成交金額"))
            volume = _number(row.get("成交張數") if market == "twse" else row.get("成交數量"))
            option_type = "put" if "售" in warrant_name else "call"
            key = (snapshot_date, stock_id)
            item = aggregate.setdefault(
                key,
                {
                    "date": snapshot_date,
                    "stock_id": stock_id,
                    "call_amount": 0.0,
                    "put_amount": 0.0,
                    "call_volume": 0.0,
                    "put_volume": 0.0,
                    "active_call_count": 0,
                    "active_put_count": 0,
                    "total_warrant_count": 0,
                    "updated_at": now,
                },
            )
            item[f"{option_type}_amount"] += amount
            item[f"{option_type}_volume"] += volume
            item[f"active_{option_type}_count"] += int(amount > 0 or volume > 0)
            item["total_warrant_count"] += 1

    rows = list(aggregate.values())
    if rows:
        upsert_many(db, _UPSERT_SQL, rows)
    return {
        "rows_upserted": len(rows),
        "stocks": len({row["stock_id"] for row in rows}),
        "dates": sorted({row["date"] for row in rows}),
        "sources": source_results,
    }


def preload_warrant_flow_cache(db: Session) -> dict[str, list[tuple[Any, ...]]]:
    """Preload up to 6 latest warrant snapshots per stock in one query."""
    by_stock: dict[str, list[tuple[Any, ...]]] = {}
    try:
        rows = db.execute(
            text(
                """
                SELECT stock_id, date, call_amount, put_amount, call_volume, put_volume,
                       active_call_count, active_put_count, total_warrant_count
                FROM (
                  SELECT stock_id, date, call_amount, put_amount, call_volume, put_volume,
                         active_call_count, active_put_count, total_warrant_count,
                         ROW_NUMBER() OVER (PARTITION BY stock_id ORDER BY date DESC) AS rn
                  FROM warrant_flow_snapshot
                )
                WHERE rn <= 6
                ORDER BY stock_id, date DESC
                """
            )
        ).fetchall()
        for row in rows:
            by_stock.setdefault(str(row[0]), []).append(tuple(row[1:]))
    except Exception:
        db.rollback()
    return by_stock


def warrant_flow_snapshot(
    db: Session,
    stock_id: str,
    *,
    preload: dict[str, list[tuple[Any, ...]]] | None = None,
) -> dict[str, Any]:
    if preload is not None:
        rows = preload.get(stock_id, ())
    else:
        rows = db.execute(
            text(
                """
                SELECT date, call_amount, put_amount, call_volume, put_volume,
                       active_call_count, active_put_count, total_warrant_count
                FROM warrant_flow_snapshot
                WHERE stock_id=:sid
                ORDER BY date DESC LIMIT 6
                """
            ),
            {"sid": stock_id},
        ).fetchall()
    if not rows:
        return {
            "stock_id": stock_id,
            "as_of": None,
            "signal": "no_data",
            "proxy_note": "公開資料無帳戶身分；此欄以權證成交額與認購/認售結構作為大額活動代理。",
        }

    latest = rows[0]
    call_amount = float(latest[1] or 0)
    put_amount = float(latest[2] or 0)
    total_amount = call_amount + put_amount
    call_share = call_amount / total_amount if total_amount > 0 else None
    put_share = put_amount / total_amount if total_amount > 0 else None
    previous_totals = [float(row[1] or 0) + float(row[2] or 0) for row in rows[1:]]
    previous_average = sum(previous_totals) / len(previous_totals) if previous_totals else None
    turnover_multiple = total_amount / previous_average if previous_average and previous_average > 0 else None

    signal = "baseline"
    impact = "insufficient_history"
    if turnover_multiple is not None:
        if total_amount >= 1_000_000 and turnover_multiple >= 2.0:
            impact = "material"
            if call_share is not None and call_share >= 0.70:
                signal = "call_activity_anomaly"
            elif put_share is not None and put_share >= 0.60:
                signal = "put_activity_anomaly"
            else:
                signal = "two_way_activity_anomaly"
        elif turnover_multiple >= 1.4:
            signal = "activity_watch"
            impact = "notable"
        else:
            signal = "normal"
            impact = "normal"

    return {
        "stock_id": stock_id,
        "as_of": str(latest[0]),
        "call_amount": call_amount,
        "put_amount": put_amount,
        "call_volume": float(latest[3] or 0),
        "put_volume": float(latest[4] or 0),
        "active_call_count": int(latest[5] or 0),
        "active_put_count": int(latest[6] or 0),
        "total_warrant_count": int(latest[7] or 0),
        "call_share_pct": round(call_share * 100, 2) if call_share is not None else None,
        "put_share_pct": round(put_share * 100, 2) if put_share is not None else None,
        "turnover_multiple": round(turnover_multiple, 2) if turnover_multiple is not None else None,
        "signal": signal,
        "impact": impact,
        "thresholds": {
            "notable_multiple": 1.4,
            "material_multiple": 2.0,
            "material_min_amount": 1_000_000,
            "call_dominance_pct": 70,
            "put_dominance_pct": 60,
        },
        "proxy_note": "公開資料無帳戶身分；此欄以權證成交額與認購/認售結構作為大額活動代理，不代表已確認的大戶行為。",
    }
