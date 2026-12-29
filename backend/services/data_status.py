from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.database import database_url
from backend.services.sql_compat import FOUR_DIGIT_STOCK_SQL
from backend.services.data_quality import (
    audit_mainforce_history_coverage,
    latest_kline_quality_audit,
)


KLINE_READY_BARS = 240


def _scalar(db: Session, sql: str, params: dict[str, Any] | None = None, default: Any = 0) -> Any:
    try:
        row = db.execute(text(sql), params or {}).fetchone()
        if not row:
            return default
        return row[0] if row[0] is not None else default
    except Exception:
        return default


def _table_summary(db: Session, table: str, *, date_col: str | None = None, stock_col: str | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "table": table,
        "rows": int(_scalar(db, f"SELECT COUNT(*) FROM {table}", default=0) or 0),
    }
    if stock_col:
        out["stocks"] = int(_scalar(db, f"SELECT COUNT(DISTINCT {stock_col}) FROM {table}", default=0) or 0)
    if date_col:
        row = db.execute(
            text(f"SELECT MIN({date_col}), MAX({date_col}), COUNT(DISTINCT {date_col}) FROM {table}")
        ).fetchone()
        out["first_date"] = str(row[0]) if row and row[0] else None
        out["latest_date"] = str(row[1]) if row and row[1] else None
        out["date_count"] = int(row[2] or 0) if row else 0
    return out


def _sqlite_storage_bytes(db: Session) -> dict[str, Any]:
    bind = db.get_bind()
    url_obj = getattr(bind, "url", None)
    url_text = str(url_obj) if url_obj is not None else str(database_url)
    if not url_text.startswith("sqlite"):
        return {"kind": "external", "bytes": None, "path": None}

    page_count = int(_scalar(db, "PRAGMA page_count", default=0) or 0)
    page_size = int(_scalar(db, "PRAGMA page_size", default=0) or 0)
    db_bytes = page_count * page_size
    db_file = getattr(url_obj, "database", None) if url_obj is not None else None
    if not db_file:
        raw_path = url_text.split(":///", 1)[-1].split("?", 1)[0]
        db_file = raw_path if raw_path else None
    if not db_file or db_file == ":memory:":
        return {
            "kind": "sqlite",
            "path": None,
            "bytes": db_bytes,
            "main_bytes": db_bytes,
            "sidecar_bytes": 0,
        }
    if db_file.startswith("./"):
        db_path = Path.cwd() / db_file[2:]
    else:
        db_path = Path(db_file)

    sidecar_bytes = 0
    for suffix in ("-wal", "-shm"):
        p = Path(str(db_path) + suffix)
        if p.exists():
            sidecar_bytes += p.stat().st_size

    return {
        "kind": "sqlite",
        "path": str(db_path),
        "bytes": db_bytes + sidecar_bytes,
        "main_bytes": db_bytes,
        "sidecar_bytes": sidecar_bytes,
    }


def _coverage_counts(db: Session, table: str, stock_col: str, date_col: str) -> dict[str, Any]:
    try:
        row = db.execute(
            text(
                f"""
                SELECT
                  COUNT(*) AS rows_n,
                  COUNT(DISTINCT {stock_col}) AS stock_n,
                  MIN({date_col}) AS first_date,
                  MAX({date_col}) AS latest_date,
                  COUNT(DISTINCT {date_col}) AS date_n
                FROM {table}
                """
            )
        ).fetchone()
    except Exception:
        row = None
    return {
        "rows": int(row[0] or 0) if row else 0,
        "stocks": int(row[1] or 0) if row else 0,
        "first_date": str(row[2]) if row and row[2] else None,
        "latest_date": str(row[3]) if row and row[3] else None,
        "date_count": int(row[4] or 0) if row else 0,
    }


def database_status(db: Session) -> dict[str, Any]:
    stock_total = int(_scalar(db, "SELECT COUNT(*) FROM stock_basic", default=0) or 0)
    tradable_total = int(
        _scalar(db, f"SELECT COUNT(*) FROM stock_basic WHERE {FOUR_DIGIT_STOCK_SQL}", default=0) or 0
    )

    kline = _coverage_counts(db, "kline_technical", "stock_id", "date")
    institutional = _coverage_counts(db, "institutional_daily", "stock_id", "date")
    custodian = _coverage_counts(db, "custodian_shareholders", "stock_id", "date")
    mainforce = _coverage_counts(db, "daily_chip", "stock_id", "date")
    etf_holdings = _coverage_counts(db, "etf_holdings", "stock_id", "date")
    convertible_bonds = _coverage_counts(db, "convertible_bond_snapshot", "stock_id", "date")
    stock_futures = _coverage_counts(db, "stock_futures_snapshot", "stock_id", "date")
    warrants = _coverage_counts(db, "warrant_flow_snapshot", "stock_id", "date")
    global_indicators = _coverage_counts(db, "global_indicator_snapshot", "symbol", "date")
    industry_events = _coverage_counts(db, "industry_event", "segment_id", "published_at")
    industry_signals = _coverage_counts(db, "segment_signal_snapshot", "segment_id", "date")
    etf_basic = _table_summary(db, "etf_basic")
    quality = latest_kline_quality_audit(db)
    try:
        mainforce_history_audit = audit_mainforce_history_coverage(db, include_as_of=True)
    except Exception:
        mainforce_history_audit = {
            "status": "unavailable",
            "ok": False,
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
        }

    kline_ready_240 = int(
        _scalar(
            db,
            """
            SELECT COUNT(*) FROM (
              SELECT stock_id
              FROM kline_technical
              GROUP BY stock_id
              HAVING COUNT(*) >= :ready_bars
            )
            """,
            {"ready_bars": KLINE_READY_BARS},
            default=0,
        )
        or 0
    )
    kline_partial = max(0, int(kline["stocks"]) - kline_ready_240)
    kline_missing = max(0, tradable_total - int(kline["stocks"]))

    etf_snapshot_days = int(etf_holdings["date_count"] or 0)
    tdcc_dates = int(custodian["date_count"] or 0)
    mainforce_history_ready = int(
        _scalar(
            db,
            """
            SELECT COUNT(*) FROM (
              SELECT stock_id FROM daily_chip
              GROUP BY stock_id
              HAVING COUNT(DISTINCT date) >= 60
            ) t
            """,
            default=0,
        )
        or 0
    )

    categories = [
        {"key": "stock_basic", "label": "股票主檔", "group": "master", "table": "stock_basic", "rows": stock_total},
        {
            "key": "kline",
            "label": "K 線",
            "group": "market",
            **kline,
            "ready_240_stocks": kline_ready_240,
            "partial_stocks": kline_partial,
            "missing_stocks": kline_missing,
        },
        {"key": "institutional", "label": "三大法人", "group": "chips", **institutional},
        {
            "key": "custodian",
            "label": "TDCC 集保戶數",
            "group": "chips",
            **custodian,
            "snapshot_days": tdcc_dates,
            "can_compare": tdcc_dates >= 2,
        },
        {
            "key": "daily_chip",
            "label": "分點/主力",
            "group": "chips",
            **mainforce,
            "history_ready_stocks": mainforce_history_ready,
            "history_ready_days": 60,
            "recent_sessions_checked": int(mainforce_history_audit.get("sessions_checked") or 0),
            "recent_incomplete_sessions": int(mainforce_history_audit.get("incomplete_session_count") or 0),
            "recent_incomplete_dates": list(mainforce_history_audit.get("incomplete_dates") or []),
            "recent_severe_gap_dates": list(mainforce_history_audit.get("severe_gap_dates") or []),
            "history_coverage_ok": bool(mainforce_history_audit.get("ok", False)),
        },
        {"key": "etf_basic", "label": "ETF 清單", "group": "etf", **etf_basic},
        {
            "key": "etf_holdings",
            "label": "ETF 持股進出",
            "group": "etf",
            **etf_holdings,
            "etf_count": int(_scalar(db, "SELECT COUNT(DISTINCT etf_id) FROM etf_holdings", default=0) or 0),
            "snapshot_days": etf_snapshot_days,
            "can_compare": etf_snapshot_days >= 2,
        },
        {"key": "convertible_bonds", "label": "可轉債", "group": "derivatives", **convertible_bonds},
        {"key": "stock_futures", "label": "股票期貨", "group": "derivatives", **stock_futures},
        {"key": "warrant_flows", "label": "權證活動代理", "group": "derivatives", **warrants},
        {"key": "global_indicators", "label": "海外指標股", "group": "supply_chain", **global_indicators},
        {"key": "industry_events", "label": "產業傳導事件", "group": "supply_chain", **industry_events},
        {"key": "industry_signals", "label": "產業綜合訊號", "group": "supply_chain", **industry_signals},
        {"key": "valuation_snapshot", "label": "估值快照", "group": "analysis", **_table_summary(db, "valuation_snapshot")},
        {"key": "screen_result_cache", "label": "篩選快取", "group": "analysis", **_table_summary(db, "screen_result_cache")},
        {
            "key": "data_quality_audit",
            "label": "K 線品質稽核",
            "group": "market",
            **_table_summary(db, "data_quality_audit"),
            "latest_date": quality.get("run_at") if quality else None,
            "affected_count": quality.get("affected_count") if quality else None,
            "fixed_count": quality.get("fixed_count") if quality else None,
            "volume_scale_suspects": quality.get("volume_scale_suspects") if quality else None,
        },
    ]

    return {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "storage": _sqlite_storage_bytes(db),
        "limits": {
            "kline_ready_bars": KLINE_READY_BARS,
            "current_runtime": "sqlite_actions_cache_or_local",
            "cloudflare_d1_max_database_bytes": 10 * 1024 * 1024 * 1024,
            "cloudflare_d1_free_account_bytes": 5 * 1024 * 1024 * 1024,
            "github_actions_cache_repository_bytes": 10 * 1024 * 1024 * 1024,
        },
        "stock_total": stock_total,
        "tradable_stock_total": tradable_total,
        "coverage": {
            "kline": {
                **kline,
                "ready_240_stocks": kline_ready_240,
                "partial_stocks": kline_partial,
                "missing_stocks": kline_missing,
            },
            "institutional": institutional,
            "custodian": {**custodian, "snapshot_days": tdcc_dates, "can_compare": tdcc_dates >= 2},
            "mainforce": {
                **mainforce,
                "history_ready_stocks": mainforce_history_ready,
                "history_ready_days": 60,
                "recent_session_audit": mainforce_history_audit,
                "recent_incomplete_dates": list(mainforce_history_audit.get("incomplete_dates") or []),
                "recent_incomplete_sessions": int(mainforce_history_audit.get("incomplete_session_count") or 0),
                "recent_severe_gap_dates": list(mainforce_history_audit.get("severe_gap_dates") or []),
            },
            "etf_holdings": {
                **etf_holdings,
                "snapshot_days": etf_snapshot_days,
                "can_compare": etf_snapshot_days >= 2,
            },
            "convertible_bonds": convertible_bonds,
            "stock_futures": stock_futures,
            "warrant_flows": warrants,
            "global_indicators": global_indicators,
            "industry_signals": industry_signals,
            "data_quality": quality,
            "mainforce_history_audit": mainforce_history_audit,
        },
        "categories": categories,
    }


def _status_for_stock(row: dict[str, Any], latest_kline_date: str | None) -> str:
    k_rows = int(row.get("kline_rows") or 0)
    if k_rows == 0:
        return "missing"
    if latest_kline_date and row.get("kline_latest") and str(row["kline_latest"]) < latest_kline_date:
        return "stale"
    if k_rows < KLINE_READY_BARS:
        return "partial"
    return "ready"


def stock_data_coverage(
    db: Session,
    *,
    q: str = "",
    market: str = "",
    kline_status: str = "",
    limit: int = 500,
    offset: int = 0,
) -> dict[str, Any]:
    latest_kline = _scalar(db, "SELECT MAX(date) FROM kline_technical", default=None)
    rows = db.execute(
        text(
            f"""
            SELECT
              s.stock_id,
              s.name,
              s.type,
              s.industry,
              COALESCE(k.rows_n, 0) AS kline_rows,
              k.first_date AS kline_first,
              k.latest_date AS kline_latest,
              COALESCE(i.rows_n, 0) AS institutional_rows,
              i.first_date AS institutional_first,
              i.latest_date AS institutional_latest,
              COALESCE(c.date_n, 0) AS custodian_dates,
              c.first_date AS custodian_first,
              c.latest_date AS custodian_latest,
              COALESCE(d.rows_n, 0) AS mainforce_rows,
              d.first_date AS mainforce_first,
              d.latest_date AS mainforce_latest,
              COALESCE(e.etf_count, 0) AS etf_holder_count
              ,COALESCE(w.rows_n, 0) AS warrant_rows
              ,w.latest_date AS warrant_latest
            FROM stock_basic s
            LEFT JOIN (
              SELECT stock_id, COUNT(*) rows_n, MIN(date) first_date, MAX(date) latest_date
              FROM kline_technical GROUP BY stock_id
            ) k ON k.stock_id = s.stock_id
            LEFT JOIN (
              SELECT stock_id, COUNT(*) rows_n, MIN(date) first_date, MAX(date) latest_date
              FROM institutional_daily GROUP BY stock_id
            ) i ON i.stock_id = s.stock_id
            LEFT JOIN (
              SELECT stock_id, COUNT(DISTINCT date) date_n, MIN(date) first_date, MAX(date) latest_date
              FROM custodian_shareholders GROUP BY stock_id
            ) c ON c.stock_id = s.stock_id
            LEFT JOIN (
              SELECT stock_id, COUNT(*) rows_n, MIN(date) first_date, MAX(date) latest_date
              FROM daily_chip GROUP BY stock_id
            ) d ON d.stock_id = s.stock_id
            LEFT JOIN (
              SELECT stock_id, COUNT(DISTINCT etf_id) etf_count
              FROM etf_holdings
              WHERE date = (SELECT MAX(date) FROM etf_holdings)
              GROUP BY stock_id
            ) e ON e.stock_id = s.stock_id
            LEFT JOIN (
              SELECT stock_id, COUNT(*) rows_n, MAX(date) latest_date
              FROM warrant_flow_snapshot GROUP BY stock_id
            ) w ON w.stock_id = s.stock_id
            WHERE {FOUR_DIGIT_STOCK_SQL.replace("stock_id", "s.stock_id")}
            ORDER BY s.stock_id
            """
        )
    ).mappings().all()

    items: list[dict[str, Any]] = []
    q_norm = q.strip().lower()
    market_norm = market.strip().lower()
    status_norm = kline_status.strip().lower()
    counts = {"ready": 0, "partial": 0, "missing": 0, "stale": 0}

    for raw in rows:
        item = dict(raw)
        item["kline_status"] = _status_for_stock(item, str(latest_kline) if latest_kline else None)
        counts[item["kline_status"]] = counts.get(item["kline_status"], 0) + 1

        haystack = " ".join(
            str(item.get(k) or "") for k in ("stock_id", "name", "industry", "type")
        ).lower()
        if q_norm and q_norm not in haystack:
            continue
        if market_norm and market_norm != "all" and str(item.get("type") or "").lower() != market_norm:
            continue
        if status_norm and status_norm != "all" and item["kline_status"] != status_norm:
            continue
        items.append(item)

    total = len(items)
    page = items[offset : offset + limit]
    return {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "latest_kline_date": str(latest_kline) if latest_kline else None,
        "ready_bars": KLINE_READY_BARS,
        "status_counts": counts,
        "total": total,
        "limit": limit,
        "offset": offset,
        "items": page,
    }
