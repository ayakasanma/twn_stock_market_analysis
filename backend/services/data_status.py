from __future__ import annotations

import math
from datetime import date, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.orm import Session

from backend.database import database_url
from backend.services.sql_compat import FOUR_DIGIT_STOCK_SQL, is_postgres, table_columns
from backend.services.data_quality import (
    audit_mainforce_history_coverage,
    audit_valuation_data,
    latest_kline_quality_audit,
    latest_valuation_quality_audit,
)


KLINE_READY_BARS = 240


def _sanitize_finite(obj: Any) -> Any:
    if obj is None or isinstance(obj, (str, bool, int)):
        return obj
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, (date, datetime)):
        return obj.isoformat()
    if isinstance(obj, dict):
        return {str(k): _sanitize_finite(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [_sanitize_finite(v) for v in obj]
    if hasattr(obj, "item"):
        try:
            return _sanitize_finite(obj.item())
        except Exception:
            pass
    return obj


def _safe_rollback(db: Session) -> None:
    try:
        db.rollback()
    except Exception:
        pass


def _finite_number_sql(db: Session, col: str) -> str:
    if is_postgres(db):
        return (
            f"({col} IS NOT NULL "
            f"AND LOWER(TRIM(CAST({col} AS TEXT))) NOT IN ('nan', 'infinity', '-infinity', 'inf', '-inf'))"
        )
    return (
        f"({col} IS NOT NULL AND typeof({col}) IN ('integer', 'real') "
        f"AND {col} > -9e999 AND {col} < 9e999)"
    )


def _valid_iso_date_sql(db: Session, col: str) -> str:
    if is_postgres(db):
        txt = f"CAST({col} AS TEXT)"
        yr = f"CAST(substr({txt}, 1, 4) AS INTEGER)"
        return (
            f"({col} IS NOT NULL AND ("
            f"({txt} ~ '^[0-9]{{4}}-((01|03|05|07|08|10|12)-(0[1-9]|[12][0-9]|3[01])"
            f"|(04|06|09|11)-(0[1-9]|[12][0-9]|30)"
            f"|02-(0[1-9]|1[0-9]|2[0-8]))$' AND substr({txt}, 1, 4) <> '0000')"
            f" OR (CASE WHEN {txt} ~ '^[0-9]{{4}}-02-29$' AND substr({txt}, 1, 4) <> '0000' "
            f"THEN (({yr} % 4 = 0) AND ({yr} % 100 <> 0 OR {yr} % 400 = 0)) "
            f"ELSE FALSE END)"
            f"))"
        )
    return (
        f"({col} IS NOT NULL AND typeof({col}) = 'text' "
        f"AND length({col}) = 10 "
        f"AND {col} GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]' "
        f"AND substr({col}, 1, 4) <> '0000' "
        f"AND date({col}) = {col})"
    )


def _scalar(db: Session, sql: str, params: dict[str, Any] | None = None, default: Any = 0) -> Any:
    try:
        row = db.execute(text(sql), params or {}).fetchone()
        if not row:
            return default
        return row[0] if row[0] is not None else default
    except Exception:
        _safe_rollback(db)
        return default


def _table_summary(db: Session, table: str, *, date_col: str | None = None, stock_col: str | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "table": table,
        "rows": int(_scalar(db, f"SELECT COUNT(*) FROM {table}", default=0) or 0),
    }
    if stock_col:
        out["stocks"] = int(_scalar(db, f"SELECT COUNT(DISTINCT {stock_col}) FROM {table}", default=0) or 0)
    if date_col:
        try:
            row = db.execute(
                text(f"SELECT MIN({date_col}), MAX({date_col}), COUNT(DISTINCT {date_col}) FROM {table}")
            ).fetchone()
        except Exception:
            _safe_rollback(db)
            row = None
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
        _safe_rollback(db)
        row = None
    return {
        "rows": int(row[0] or 0) if row else 0,
        "stocks": int(row[1] or 0) if row else 0,
        "first_date": str(row[2]) if row and row[2] else None,
        "latest_date": str(row[3]) if row and row[3] else None,
        "date_count": int(row[4] or 0) if row else 0,
    }


def _empty_valuation_audit() -> dict[str, Any]:
    return {
        "status": "unavailable",
        "ok": False,
        "as_of": None,
        "rows_checked": 0,
        "affected_count": 0,
        "fixed_count": 0,
        "eps_rows_total": 0,
        "eps_stocks_total": 0,
        "eps_source_counts": {},
        "pe_implied_row_count": 0,
        "pe_implied_stock_count": 0,
        "under_4q_stock_count": 0,
        "shallow_eps_stock_count": 0,
        "eps_quarter_gap_stock_count": 0,
        "revenue_rows_total": 0,
        "revenue_stocks_total": 0,
        "revenue_latest_date": None,
        "revenue_null_yoy_recent_3m_stocks": 0,
        "revenue_gap_stock_count": 0,
        "monthly_pe_rows_total": 0,
        "monthly_pe_valid_stocks": 0,
        "monthly_pe_ge_20m_stocks": 0,
        "monthly_pe_outlier_rows": 0,
        "split_discontinuity_stock_count": 0,
        "market_valuation_rows_total": 0,
        "market_valuation_stocks_total": 0,
        "market_valuation_latest_date": None,
        "pb_covered_stocks": 0,
        "yield_covered_stocks": 0,
        "official_pe_covered_stocks": 0,
        "official_pe_divergence_count": 0,
        "snapshot_stocks_total": 0,
        "snapshot_as_of": None,
        "snapshot_status_counts": {},
        "tdr_in_capital_snapshot_count": 0,
    }


def _quarterly_eps_status(db: Session, valuation_audit: dict[str, Any]) -> dict[str, Any]:
    cols = table_columns(db, "quarterly_eps")
    out: dict[str, Any] = {
        "rows": 0,
        "stocks": 0,
        "first_date": None,
        "latest_date": None,
        "date_count": 0,
        "real_rows": 0,
        "pe_implied_rows": 0,
        "pe_implied_stocks": 0,
        "stocks_ge_4q": 0,
        "stocks_ge_16q": 0,
        "avg_quarters_per_stock": 0.0,
        "under_4q_stocks": int(valuation_audit.get("under_4q_stock_count") or 0),
        "shallow_eps_stocks": int(valuation_audit.get("shallow_eps_stock_count") or 0),
        "quarter_gap_stocks": int(valuation_audit.get("eps_quarter_gap_stock_count") or 0),
        "source_counts": dict(valuation_audit.get("eps_source_counts") or {}),
    }
    if not {"stock_id", "date"} <= cols:
        return out
    out.update(_coverage_counts(db, "quarterly_eps", "stock_id", "date"))
    has_source = "source" in cols
    has_eps = "eps_basic" in cols
    has_yq = "year" in cols and "quarter" in cols
    pg = is_postgres(db)
    valid_date_sql = _valid_iso_date_sql(db, "date")
    date_q_expr = (
        "substr(CAST(date AS TEXT), 1, 4) || 'Q' || "
        "CAST(((CAST(substr(CAST(date AS TEXT), 6, 2) AS INTEGER) - 1) / 3) + 1 AS TEXT)"
        if pg
        else "substr(date, 1, 4) || 'Q' || CAST(((CAST(substr(date, 6, 2) AS INTEGER) - 1) / 3) + 1 AS TEXT)"
    )
    if has_yq:
        if pg:
            q_key_expr = (
                "CASE "
                "WHEN year IS NOT NULL AND quarter IS NOT NULL "
                "AND TRIM(CAST(year AS TEXT)) ~ '^(19[0-9]{2}|20[0-9]{2}|21[0-9]{2}|2200)$' "
                "AND TRIM(CAST(quarter AS TEXT)) ~ '^[1-4]$' "
                "THEN TRIM(CAST(year AS TEXT)) || 'Q' || TRIM(CAST(quarter AS TEXT)) "
                f"WHEN {valid_date_sql} THEN {date_q_expr} "
                "ELSE NULL END"
            )
        else:
            q_key_expr = (
                "CASE "
                "WHEN year IS NOT NULL AND quarter IS NOT NULL "
                "AND typeof(year) IN ('integer', 'real') AND year > -9e999 AND year < 9e999 "
                "AND CAST(year AS INTEGER) = year AND year BETWEEN 1900 AND 2200 "
                "AND typeof(quarter) IN ('integer', 'real') AND quarter > -9e999 AND quarter < 9e999 "
                "AND CAST(quarter AS INTEGER) = quarter AND quarter BETWEEN 1 AND 4 "
                "THEN CAST(CAST(year AS INTEGER) AS TEXT) || 'Q' || CAST(CAST(quarter AS INTEGER) AS TEXT) "
                f"WHEN {valid_date_sql} THEN {date_q_expr} "
                "ELSE NULL END"
            )
    else:
        q_key_expr = f"CASE WHEN {valid_date_sql} THEN {date_q_expr} ELSE NULL END"

    real_conds = ["stock_id IS NOT NULL AND TRIM(stock_id) <> ''", f"({q_key_expr}) IS NOT NULL"]
    if has_source:
        real_conds.append("LOWER(TRIM(COALESCE(source, ''))) <> 'pe_implied'")
    if has_eps:
        real_conds.append(_finite_number_sql(db, "eps_basic"))
    real_where = " AND ".join(real_conds)
    out["real_rows"] = int(
        _scalar(db, f"SELECT COUNT(*) FROM quarterly_eps WHERE {real_where}", default=0) or 0
    )
    if has_source:
        try:
            imp_row = db.execute(
                text(
                    """
                    SELECT COUNT(*), COUNT(DISTINCT stock_id)
                    FROM quarterly_eps
                    WHERE LOWER(TRIM(COALESCE(source, ''))) = 'pe_implied'
                    """
                )
            ).fetchone()
            if imp_row:
                out["pe_implied_rows"] = int(imp_row[0] or 0)
                out["pe_implied_stocks"] = int(imp_row[1] or 0)
        except Exception:
            _safe_rollback(db)
        try:
            src_rows = db.execute(
                text(
                    """
                    SELECT COALESCE(NULLIF(TRIM(source), ''), 'unknown') AS src, COUNT(*)
                    FROM quarterly_eps
                    GROUP BY COALESCE(NULLIF(TRIM(source), ''), 'unknown')
                    ORDER BY src
                    """
                )
            ).fetchall()
            out["source_counts"] = {str(r[0]): int(r[1] or 0) for r in src_rows}
        except Exception:
            _safe_rollback(db)
    try:
        depth_row = db.execute(
            text(
                f"""
                SELECT
                  SUM(CASE WHEN q_cnt >= 4 THEN 1 ELSE 0 END) AS ge_4q,
                  SUM(CASE WHEN q_cnt >= 16 THEN 1 ELSE 0 END) AS ge_16q,
                  AVG(q_cnt) AS avg_q
                FROM (
                  SELECT TRIM(stock_id) AS sid, COUNT(DISTINCT {q_key_expr}) AS q_cnt
                  FROM quarterly_eps
                  WHERE {real_where}
                  GROUP BY TRIM(stock_id)
                ) t
                """
            )
        ).fetchone()
        if depth_row:
            out["stocks_ge_4q"] = int(depth_row[0] or 0)
            out["stocks_ge_16q"] = int(depth_row[1] or 0)
            avg_val = depth_row[2]
            if avg_val is not None:
                try:
                    avg_f = float(avg_val)
                    out["avg_quarters_per_stock"] = round(avg_f, 2) if math.isfinite(avg_f) else 0.0
                except (TypeError, ValueError, OverflowError):
                    out["avg_quarters_per_stock"] = 0.0
    except Exception:
        _safe_rollback(db)
    return out


def _monthly_revenue_status(db: Session, valuation_audit: dict[str, Any]) -> dict[str, Any]:
    cols = table_columns(db, "monthly_revenue")
    out: dict[str, Any] = {
        "rows": 0,
        "stocks": 0,
        "first_date": None,
        "latest_date": None,
        "date_count": 0,
        "stocks_ge_12m": 0,
        "null_yoy_recent_3m_stocks": int(valuation_audit.get("revenue_null_yoy_recent_3m_stocks") or 0),
        "gap_stocks": int(valuation_audit.get("revenue_gap_stock_count") or 0),
    }
    if not {"stock_id", "date"} <= cols:
        return out
    out.update(_coverage_counts(db, "monthly_revenue", "stock_id", "date"))
    pg = is_postgres(db)
    valid_date_sql = _valid_iso_date_sql(db, "date")
    date_ym_expr = "substr(CAST(date AS TEXT), 1, 7)" if pg else "substr(date, 1, 7)"
    if "revenue_year" in cols and "revenue_month" in cols:
        if pg:
            ym_expr = (
                "CASE "
                "WHEN revenue_year IS NOT NULL AND revenue_month IS NOT NULL "
                "AND TRIM(CAST(revenue_year AS TEXT)) ~ '^(19[0-9]{2}|20[0-9]{2}|21[0-9]{2}|2200)$' "
                "AND TRIM(CAST(revenue_month AS TEXT)) ~ '^(0?[1-9]|1[0-2])$' "
                "THEN TRIM(CAST(revenue_year AS TEXT)) || '-' || "
                "LPAD(CAST(CAST(TRIM(CAST(revenue_month AS TEXT)) AS INTEGER) AS TEXT), 2, '0') "
                f"WHEN {valid_date_sql} THEN {date_ym_expr} "
                "ELSE NULL END"
            )
        else:
            ym_expr = (
                "CASE "
                "WHEN revenue_year IS NOT NULL AND revenue_month IS NOT NULL "
                "AND typeof(revenue_year) IN ('integer', 'real') AND revenue_year > -9e999 AND revenue_year < 9e999 "
                "AND CAST(revenue_year AS INTEGER) = revenue_year AND revenue_year BETWEEN 1900 AND 2200 "
                "AND typeof(revenue_month) IN ('integer', 'real') AND revenue_month > -9e999 AND revenue_month < 9e999 "
                "AND CAST(revenue_month AS INTEGER) = revenue_month AND revenue_month BETWEEN 1 AND 12 "
                "THEN CAST(CAST(revenue_year AS INTEGER) AS TEXT) || '-' || "
                "CASE WHEN CAST(revenue_month AS INTEGER) < 10 THEN '0' ELSE '' END || "
                "CAST(CAST(revenue_month AS INTEGER) AS TEXT) "
                f"WHEN {valid_date_sql} THEN {date_ym_expr} "
                "ELSE NULL END"
            )
    else:
        ym_expr = f"CASE WHEN {valid_date_sql} THEN {date_ym_expr} ELSE NULL END"
    rev_where_parts = ["stock_id IS NOT NULL AND TRIM(stock_id) <> ''", f"({ym_expr}) IS NOT NULL"]
    if "revenue" in cols:
        rev_where_parts.append(_finite_number_sql(db, "revenue"))
    rev_where = " AND ".join(rev_where_parts)
    out["stocks_ge_12m"] = int(
        _scalar(
            db,
            f"""
            SELECT COUNT(*) FROM (
              SELECT TRIM(stock_id) AS sid
              FROM monthly_revenue
              WHERE {rev_where}
              GROUP BY TRIM(stock_id)
              HAVING COUNT(DISTINCT {ym_expr}) >= 12
            ) t
            """,
            default=0,
        )
        or 0
    )
    return out


def _monthly_pe_status(db: Session) -> dict[str, Any]:
    cols = table_columns(db, "monthly_pe")
    out: dict[str, Any] = {
        "rows": 0,
        "stocks": 0,
        "first_date": None,
        "latest_date": None,
        "date_count": 0,
        "valid_stocks": 0,
        "ready_20m_stocks": 0,
        "outlier_rows": 0,
    }
    if not {"stock_id", "ym"} <= cols:
        return out
    out.update(_coverage_counts(db, "monthly_pe", "stock_id", "ym"))
    if "pe" not in cols:
        return out
    finite_pe = _finite_number_sql(db, "pe")
    valid_pe_sql = f"{finite_pe} AND pe > 0 AND pe < 200"
    outlier_pe_sql = f"pe IS NOT NULL AND (NOT {finite_pe} OR pe <= 0 OR pe >= 200)"
    try:
        row = db.execute(
            text(
                f"""
                SELECT
                  COUNT(*) AS valid_stocks,
                  SUM(CASE WHEN m_cnt >= 20 THEN 1 ELSE 0 END) AS ready_20m
                FROM (
                  SELECT stock_id, COUNT(DISTINCT ym) AS m_cnt
                  FROM monthly_pe
                  WHERE {valid_pe_sql}
                  GROUP BY stock_id
                ) t
                """
            )
        ).fetchone()
        if row:
            out["valid_stocks"] = int(row[0] or 0)
            out["ready_20m_stocks"] = int(row[1] or 0)
    except Exception:
        _safe_rollback(db)
    out["outlier_rows"] = int(
        _scalar(db, f"SELECT COUNT(*) FROM monthly_pe WHERE {outlier_pe_sql}", default=0) or 0
    )
    return out


def _daily_market_valuation_status(db: Session, valuation_audit: dict[str, Any]) -> dict[str, Any]:
    cols = table_columns(db, "daily_market_valuation")
    out: dict[str, Any] = {
        "rows": 0,
        "stocks": 0,
        "first_date": None,
        "latest_date": None,
        "date_count": 0,
        "pb_covered_stocks": 0,
        "yield_covered_stocks": 0,
        "official_pe_covered_stocks": 0,
    }
    if not {"stock_id", "date"} <= cols:
        return out
    out.update(_coverage_counts(db, "daily_market_valuation", "stock_id", "date"))
    if "pb_ratio" in cols:
        pb_cond = f"{_finite_number_sql(db, 'pb_ratio')} AND pb_ratio > 0"
        out["pb_covered_stocks"] = int(
            _scalar(db, f"SELECT COUNT(DISTINCT stock_id) FROM daily_market_valuation WHERE {pb_cond}", default=0)
            or 0
        )
    if "dividend_yield" in cols:
        dy_cond = f"{_finite_number_sql(db, 'dividend_yield')} AND dividend_yield >= 0"
        out["yield_covered_stocks"] = int(
            _scalar(db, f"SELECT COUNT(DISTINCT stock_id) FROM daily_market_valuation WHERE {dy_cond}", default=0)
            or 0
        )
    if "official_pe" in cols:
        pe_cond = f"{_finite_number_sql(db, 'official_pe')} AND official_pe > 0"
        out["official_pe_covered_stocks"] = int(
            _scalar(db, f"SELECT COUNT(DISTINCT stock_id) FROM daily_market_valuation WHERE {pe_cond}", default=0)
            or 0
        )
    return out


def _stock_capital_status(db: Session, valuation_audit: dict[str, Any]) -> dict[str, Any]:
    cols = table_columns(db, "stock_capital_snapshot")
    out: dict[str, Any] = {
        "rows": 0,
        "stocks": 0,
        "first_date": None,
        "latest_date": None,
        "date_count": 0,
        "tdr_rows": 0,
    }
    if not {"stock_id", "date"} <= cols:
        return out
    out.update(_coverage_counts(db, "stock_capital_snapshot", "stock_id", "date"))
    out["tdr_rows"] = int(
        _scalar(
            db,
            "SELECT COUNT(*) FROM stock_capital_snapshot WHERE TRIM(stock_id) LIKE '91%' OR LENGTH(TRIM(stock_id)) != 4",
            default=int(valuation_audit.get("tdr_in_capital_snapshot_count") or 0),
        )
        or 0
    )
    return out


def _forward_eps_status(db: Session) -> dict[str, Any]:
    cols = table_columns(db, "forward_eps_estimate")
    out: dict[str, Any] = {
        "rows": 0,
        "stocks": 0,
        "first_date": None,
        "latest_date": None,
        "date_count": 0,
        "status_counts": {},
        "approved_rows": 0,
        "pending_rows": 0,
        "rejected_rows": 0,
        "approved_stocks": 0,
        "pending_stocks": 0,
    }
    if "stock_id" not in cols:
        return out
    date_col = "published_at" if "published_at" in cols else ("updated_at" if "updated_at" in cols else None)
    if date_col:
        out.update(_coverage_counts(db, "forward_eps_estimate", "stock_id", date_col))
    else:
        out["rows"] = int(_scalar(db, "SELECT COUNT(*) FROM forward_eps_estimate", default=0) or 0)
        out["stocks"] = int(_scalar(db, "SELECT COUNT(DISTINCT stock_id) FROM forward_eps_estimate", default=0) or 0)
    if "review_status" in cols:
        try:
            rows = db.execute(
                text(
                    """
                    SELECT LOWER(COALESCE(NULLIF(TRIM(review_status), ''), 'unknown')) AS st,
                           COUNT(*) AS row_n,
                           COUNT(DISTINCT stock_id) AS stock_n
                    FROM forward_eps_estimate
                    GROUP BY LOWER(COALESCE(NULLIF(TRIM(review_status), ''), 'unknown'))
                    ORDER BY st
                    """
                )
            ).fetchall()
            status_counts: dict[str, int] = {}
            stock_counts: dict[str, int] = {}
            for r in rows:
                st = str(r[0])
                status_counts[st] = int(r[1] or 0)
                stock_counts[st] = int(r[2] or 0)
            out["status_counts"] = status_counts
            out["approved_rows"] = status_counts.get("approved", 0)
            out["pending_rows"] = status_counts.get("pending", 0)
            out["rejected_rows"] = status_counts.get("rejected", 0)
            out["approved_stocks"] = stock_counts.get("approved", 0)
            out["pending_stocks"] = stock_counts.get("pending", 0)
        except Exception:
            _safe_rollback(db)
    return out


def _valuation_snapshot_status(db: Session, valuation_audit: dict[str, Any]) -> dict[str, Any]:
    cols = table_columns(db, "valuation_snapshot")
    out: dict[str, Any] = {
        "table": "valuation_snapshot",
        "rows": 0,
        "latest_date": None,
        "status_counts": {},
        "ok_stocks": 0,
        "valuation_audit_ok": bool(valuation_audit.get("ok", False)),
        "valuation_audit_status": str(valuation_audit.get("status") or "unavailable"),
    }
    if not cols:
        return out
    out["rows"] = int(_scalar(db, "SELECT COUNT(*) FROM valuation_snapshot", default=0) or 0)
    if "as_of" in cols:
        latest_as_of = _scalar(
            db,
            f"SELECT MAX(as_of) FROM valuation_snapshot WHERE {_valid_iso_date_sql(db, 'as_of')}",
            default=None,
        )
        out["latest_date"] = str(latest_as_of) if latest_as_of else None
    if "status" in cols:
        try:
            rows = db.execute(
                text(
                    """
                    SELECT COALESCE(NULLIF(TRIM(status), ''), 'unknown') AS st, COUNT(*)
                    FROM valuation_snapshot
                    GROUP BY COALESCE(NULLIF(TRIM(status), ''), 'unknown')
                    ORDER BY st
                    """
                )
            ).fetchall()
            status_counts = {str(r[0]): int(r[1] or 0) for r in rows}
            out["status_counts"] = status_counts
            out["ok_stocks"] = sum(cnt for st, cnt in status_counts.items() if st.startswith("ok_"))
        except Exception:
            _safe_rollback(db)
    return out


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
    try:
        quality = latest_kline_quality_audit(db)
        if not isinstance(quality, dict):
            quality = None
    except Exception:
        _safe_rollback(db)
        quality = None
    try:
        mainforce_history_audit = audit_mainforce_history_coverage(db, include_as_of=True)
        if not isinstance(mainforce_history_audit, dict):
            raise ValueError("mainforce_history_audit did not return a dict")
    except Exception:
        _safe_rollback(db)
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
    try:
        valuation_audit = audit_valuation_data(db, record_audit=False)
        if not isinstance(valuation_audit, dict):
            valuation_audit = _empty_valuation_audit()
    except Exception:
        _safe_rollback(db)
        valuation_audit = _empty_valuation_audit()
    try:
        valuation_quality_audit = latest_valuation_quality_audit(db)
        if not isinstance(valuation_quality_audit, dict):
            valuation_quality_audit = None
    except Exception:
        _safe_rollback(db)
        valuation_quality_audit = None

    quarterly_eps_cov = _quarterly_eps_status(db, valuation_audit)
    monthly_revenue_cov = _monthly_revenue_status(db, valuation_audit)
    monthly_pe_cov = _monthly_pe_status(db)
    daily_market_valuation_cov = _daily_market_valuation_status(db, valuation_audit)
    stock_capital_cov = _stock_capital_status(db, valuation_audit)
    forward_eps_cov = _forward_eps_status(db)
    valuation_snapshot_cov = _valuation_snapshot_status(db, valuation_audit)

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
        {"key": "valuation_snapshot", "label": "估值快照", "group": "analysis", **valuation_snapshot_cov},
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
        {"key": "quarterly_eps", "label": "季度 EPS", "group": "valuation", "table": "quarterly_eps", **quarterly_eps_cov},
        {"key": "monthly_revenue", "label": "月營收", "group": "valuation", "table": "monthly_revenue", **monthly_revenue_cov},
        {"key": "monthly_pe", "label": "月均本益比", "group": "valuation", "table": "monthly_pe", **monthly_pe_cov},
        {
            "key": "daily_market_valuation",
            "label": "官方市場估值",
            "group": "valuation",
            "table": "daily_market_valuation",
            **daily_market_valuation_cov,
        },
        {
            "key": "stock_capital_snapshot",
            "label": "股本快照",
            "group": "valuation",
            "table": "stock_capital_snapshot",
            **stock_capital_cov,
        },
        {
            "key": "forward_eps_estimate",
            "label": "法人共識預估",
            "group": "valuation",
            "table": "forward_eps_estimate",
            **forward_eps_cov,
        },
        {
            "key": "valuation_quality_audit",
            "label": "估值品質稽核",
            "group": "valuation",
            "table": "data_quality_audit",
            "rows": int(
                _scalar(
                    db,
                    "SELECT COUNT(*) FROM data_quality_audit WHERE check_type = 'valuation'",
                    default=0,
                )
                or 0
            ),
            "status": valuation_audit.get("status"),
            "ok": bool(valuation_audit.get("ok", False)),
            "as_of": valuation_audit.get("as_of"),
            "latest_date": (valuation_quality_audit or {}).get("run_at") or valuation_audit.get("run_at"),
            "affected_count": valuation_audit.get("affected_count"),
            "pe_implied_rows": valuation_audit.get("pe_implied_row_count"),
            "under_4q_stocks": valuation_audit.get("under_4q_stock_count"),
            "shallow_eps_stocks": valuation_audit.get("shallow_eps_stock_count"),
            "split_discontinuity_stocks": valuation_audit.get("split_discontinuity_stock_count"),
            "official_pe_divergence_count": valuation_audit.get("official_pe_divergence_count"),
        },
    ]

    return _sanitize_finite(
        {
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
                "quarterly_eps": quarterly_eps_cov,
                "monthly_revenue": monthly_revenue_cov,
                "monthly_pe": monthly_pe_cov,
                "daily_market_valuation": daily_market_valuation_cov,
                "stock_capital_snapshot": stock_capital_cov,
                "forward_eps_estimate": forward_eps_cov,
                "valuation_snapshot": valuation_snapshot_cov,
                "valuation_audit": valuation_audit,
                "valuation_quality_audit": valuation_quality_audit,
            },
            "categories": categories,
        }
    )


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
    from backend.services.etf_holdings_loader import _scoped_etf_ids

    latest_kline = _scalar(db, "SELECT MAX(date) FROM kline_technical", default=None)
    valid_etf_date_sql = (
        "etf_id IS NOT NULL AND TRIM(etf_id) <> '' "
        f"AND {_valid_iso_date_sql(db, 'date')}"
    )
    scoped_etf_ids = _scoped_etf_ids(db)
    etf_scope_sql = ""
    params: dict[str, Any] = {}
    if scoped_etf_ids == []:
        etf_scope_sql = "AND 1 = 0"
    elif scoped_etf_ids is not None:
        etf_scope_sql = "AND etf_id IN :scoped_etf_ids"
        params["scoped_etf_ids"] = scoped_etf_ids
    stmt = text(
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
          SELECT h.stock_id, COUNT(DISTINCT h.etf_id) AS etf_count
          FROM etf_holdings h
          JOIN (
            SELECT etf_id, MAX(date) AS max_date
            FROM etf_holdings
            WHERE {valid_etf_date_sql}
              {etf_scope_sql}
            GROUP BY etf_id
          ) latest_e ON latest_e.etf_id = h.etf_id AND latest_e.max_date = h.date
          GROUP BY h.stock_id
        ) e ON e.stock_id = s.stock_id
        LEFT JOIN (
          SELECT stock_id, COUNT(*) rows_n, MAX(date) latest_date
          FROM warrant_flow_snapshot GROUP BY stock_id
        ) w ON w.stock_id = s.stock_id
        WHERE {FOUR_DIGIT_STOCK_SQL.replace("stock_id", "s.stock_id")}
        ORDER BY s.stock_id
        """
    )
    if scoped_etf_ids:
        stmt = stmt.bindparams(bindparam("scoped_etf_ids", expanding=True))
    rows = db.execute(stmt, params).mappings().all()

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
