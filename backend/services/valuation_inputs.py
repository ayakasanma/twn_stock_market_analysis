"""Governed inputs for valuation v2.

Approved estimates and catalyst assumptions live in version-controlled JSON.
The database also accepts pending discoveries, but pending rows never affect an
automatic valuation recommendation.
"""
from __future__ import annotations

import json
import hashlib
import math
import re
import statistics
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

import requests
from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.services.bulk_write import upsert_many
from backend.services.db_migrations import ensure_valuation_tables
from backend.services.scheduled_refresh import taipei_today
from backend.services.sql_compat import table_columns

DATA_DIR = Path(__file__).resolve().parents[1] / "data"
ESTIMATES_PATH = DATA_DIR / "valuation_estimates.json"
CATALYSTS_PATH = DATA_DIR / "valuation_catalysts.json"
TWSE_CAPITAL_URL = "https://openapi.twse.com.tw/v1/opendata/t187ap03_L"
TPEX_CAPITAL_URL = "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O"
TWSE_MARKET_VALUATION_URL = "https://openapi.twse.com.tw/v1/exchangeReport/BWIBBU_ALL"
TPEX_MARKET_VALUATION_URL = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_peratio_analysis"
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$", re.ASCII)
_CB_INACTIVE_STATUSES = frozenset({"已下市", "已終止", "已到期"})
INSTITUTION_ALIASES = {
    "花旗": "花旗證券",
    "高盛": "高盛證券",
    "兆豐": "兆豐國際投顧",
    "摩根士丹利": "摩根士丹利",
    "大摩": "摩根士丹利",
    "摩根大通": "摩根大通",
    "小摩": "摩根大通",
    "里昂": "里昂證券",
    "瑞銀": "瑞銀證券",
    "美銀": "美銀證券",
    "凱基": "凱基投顧",
}


def _load_json(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return payload if isinstance(payload, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _roc_date(value: Any) -> str | None:
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text_val = str(value or "").strip()
    if not text_val:
        return None
    if text_val.isascii() and re.fullmatch(r"\d{8}", text_val):
        try:
            year = int(text_val[:4])
            if 1900 <= year <= 2200:
                return date(year, int(text_val[4:6]), int(text_val[6:8])).isoformat()
        except ValueError:
            return None
        return None
    if text_val.isascii() and re.fullmatch(r"\d{7}", text_val):
        try:
            roc_y = int(text_val[:3])
            if roc_y <= 0:
                return None
            year = roc_y + 1911
            if 1900 <= year <= 2200:
                return date(year, int(text_val[3:5]), int(text_val[5:7])).isoformat()
        except ValueError:
            return None
        return None
    sep = re.fullmatch(
        r"(\d{2,4})\s*[./年-]\s*(\d{1,2})\s*[./月-]\s*(\d{1,2})\s*日?",
        text_val,
        flags=re.ASCII,
    )
    if sep:
        try:
            y = int(sep.group(1))
            if y <= 0:
                return None
            year = y + 1911 if y < 1911 else y
            if 1900 <= year <= 2200:
                return date(year, int(sep.group(2)), int(sep.group(3))).isoformat()
        except ValueError:
            return None
    return None


def _extract_candidate_stock_id(
    content: str,
    stock_names: list[tuple[str, str]],
) -> str:
    """Extract a Taiwan stock ID from headline text without mistaking calendar years (e.g. 2027年) for stock IDs."""
    valid_ids = {sid for sid, _ in stock_names}
    # 1. Explicit parenthesized stock code, e.g. 台積電(2330) or 大成鋼（2027）.
    for match in re.finditer(r"[(\（]\s*(\d{4})(?:\.TW|\.TWO)?\s*[)\）]", content, re.I):
        cand = match.group(1)
        if cand in valid_ids:
            return cand
    # 2. Exact company name match (length >= 3 avoids noisy 2-char collisions).
    by_name = next((sid for sid, name in stock_names if len(name) >= 3 and name in content), "")
    if by_name:
        return by_name
    # 3. Bare 4-digit token excluding calendar years (2000-2049) or date/year tokens.
    for match in re.finditer(r"(?<!\d)(\d{4})(?!\d)", content):
        cand = match.group(1)
        if cand not in valid_ids:
            continue
        end_pos = match.end()
        trailing = content[end_pos : end_pos + 3].lstrip()
        if trailing.startswith(("年", "/", "-", ".", "Q", "q")):
            continue
        if 2000 <= int(cand) <= 2049:
            continue
        return cand
    return ""


def _is_common_stock_4digit(sid: str) -> bool:
    return sid.isascii() and sid.isdigit() and len(sid) == 4 and not sid.startswith("91")


def _valid_iso_date(value: Any) -> str | None:
    text_val = str(value or "").strip()[:10]
    if not _ISO_DATE_RE.match(text_val):
        return None
    try:
        return date.fromisoformat(text_val).isoformat()
    except ValueError:
        return None


def _first_present(row: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        if key in row and row[key] is not None:
            val = row[key]
            if not isinstance(val, str) or val.strip() != "":
                return val
    return None


def _parse_optional_metric(value: Any, *, allow_zero: bool = False) -> float | None:
    if value is None or isinstance(value, bool) or (
        type(value).__module__ == "numpy" and type(value).__name__ in ("bool", "bool_")
    ):
        return None
    if isinstance(value, str):
        cleaned = value.strip().replace(",", "").replace("%", "")
        if cleaned.lower() in {"", "-", "--", "n/a", "na", "nan", "none", "null"}:
            return None
        raw: Any = cleaned
    else:
        raw = value
    try:
        fv = float(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(fv):
        return None
    if allow_zero:
        return fv if fv >= 0.0 else None
    return fv if fv > 0.0 else None


def _parse_optional_dividend_year(value: Any) -> int | None:
    if value is None or isinstance(value, bool) or (
        type(value).__module__ == "numpy" and type(value).__name__ in ("bool", "bool_")
    ):
        return None
    if isinstance(value, int):
        y = int(value)
    elif isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            return None
        y = int(value)
    else:
        s = str(value).strip()
        if not s or not (s.isascii() and s.isdigit() and len(s) <= 4):
            return None
        try:
            y = int(s)
        except ValueError:
            return None
    if 0 < y < 1911:
        y += 1911
    return y if 1900 <= y <= 2200 else None


def _delete_approved_by_ids(
    db: Session,
    table_name: str,
    id_column: str,
    stale_ids: list[str],
) -> int:
    if not stale_ids:
        return 0
    deleted = 0
    for idx in range(0, len(stale_ids), 500):
        chunk = stale_ids[idx : idx + 500]
        placeholders = ",".join(f":id{n}" for n in range(len(chunk)))
        params = {f"id{n}": val for n, val in enumerate(chunk)}
        res = db.execute(
            text(
                f"""
                DELETE FROM {table_name}
                WHERE review_status = 'approved' AND {id_column} IN ({placeholders})
                """
            ),
            params,
        )
        deleted += int(res.rowcount or 0) if res.rowcount is not None and res.rowcount >= 0 else len(chunk)
    return deleted


def sync_curated_valuation_inputs(db: Session) -> dict[str, int]:
    ensure_valuation_tables(db)
    now = datetime.now().isoformat(timespec="seconds")

    est_payload = _load_json(ESTIMATES_PATH)
    est_rows = est_payload.get("estimates")
    can_prune_estimates = isinstance(est_rows, list)
    active_estimate_ids: set[str] = set()
    estimate_count = 0
    for row in est_rows if isinstance(est_rows, list) else []:
        if not isinstance(row, dict) or row.get("review_status") != "approved":
            continue
        eid = str(row.get("estimate_id") or "").strip()
        if not eid:
            continue
        active_estimate_ids.add(eid)
        db.execute(
            text(
                """
                INSERT INTO forward_eps_estimate(
                  estimate_id, stock_id, target_year, eps, institution, source_url,
                  source_title, published_at, discovered_at, review_status,
                  reviewed_at, notes, updated_at
                ) VALUES(
                  :estimate_id, :stock_id, :target_year, :eps, :institution, :source_url,
                  :source_title, :published_at, :discovered_at, 'approved',
                  :reviewed_at, :notes, :updated_at
                )
                ON CONFLICT(estimate_id) DO UPDATE SET
                  stock_id=excluded.stock_id, target_year=excluded.target_year, eps=excluded.eps,
                  institution=excluded.institution, source_url=excluded.source_url,
                  source_title=excluded.source_title, published_at=excluded.published_at,
                  review_status='approved', reviewed_at=excluded.reviewed_at,
                  notes=excluded.notes, updated_at=excluded.updated_at
                """
            ),
            {
                **row,
                "estimate_id": eid,
                "discovered_at": row.get("discovered_at") or now,
                "reviewed_at": row.get("reviewed_at") or now,
                "updated_at": now,
            },
        )
        estimate_count += 1

    pruned_estimates = 0
    if can_prune_estimates:
        existing_est_ids = {
            str(r[0])
            for r in db.execute(
                text("SELECT estimate_id FROM forward_eps_estimate WHERE review_status = 'approved'")
            ).fetchall()
            if r and r[0]
        }
        stale_est_ids = sorted(existing_est_ids - active_estimate_ids)
        pruned_estimates = _delete_approved_by_ids(
            db, "forward_eps_estimate", "estimate_id", stale_est_ids
        )

    cat_payload = _load_json(CATALYSTS_PATH)
    cat_rows = cat_payload.get("scenarios")
    can_prune_catalysts = isinstance(cat_rows, list)
    active_catalyst_ids: set[str] = set()
    catalyst_count = 0
    for row in cat_rows if isinstance(cat_rows, list) else []:
        if not isinstance(row, dict) or row.get("review_status") != "approved":
            continue
        cid = str(row.get("scenario_id") or "").strip()
        if not cid:
            continue
        active_catalyst_ids.add(cid)
        db.execute(
            text(
                """
                INSERT INTO catalyst_scenario(
                  scenario_id, stock_id, title, target_period, shipment_start_quarter,
                  units_low, units_base, units_high, asp, fx_rate, attribution_ratio,
                  net_margin, diluted_shares, source_type, source_name, source_url,
                  published_at, review_status, notes, updated_at
                ) VALUES(
                  :scenario_id, :stock_id, :title, :target_period, :shipment_start_quarter,
                  :units_low, :units_base, :units_high, :asp, :fx_rate, :attribution_ratio,
                  :net_margin, :diluted_shares, :source_type, :source_name, :source_url,
                  :published_at, 'approved', :notes, :updated_at
                )
                ON CONFLICT(scenario_id) DO UPDATE SET
                  stock_id=excluded.stock_id, title=excluded.title, target_period=excluded.target_period,
                  shipment_start_quarter=excluded.shipment_start_quarter,
                  units_low=excluded.units_low, units_base=excluded.units_base,
                  units_high=excluded.units_high, asp=excluded.asp, fx_rate=excluded.fx_rate,
                  attribution_ratio=excluded.attribution_ratio, net_margin=excluded.net_margin,
                  diluted_shares=excluded.diluted_shares, source_type=excluded.source_type,
                  source_name=excluded.source_name, source_url=excluded.source_url,
                  published_at=excluded.published_at, review_status='approved',
                  notes=excluded.notes, updated_at=excluded.updated_at
                """
            ),
            {**row, "scenario_id": cid, "updated_at": now},
        )
        catalyst_count += 1

    pruned_catalysts = 0
    if can_prune_catalysts:
        existing_cat_ids = {
            str(r[0])
            for r in db.execute(
                text("SELECT scenario_id FROM catalyst_scenario WHERE review_status = 'approved'")
            ).fetchall()
            if r and r[0]
        }
        stale_cat_ids = sorted(existing_cat_ids - active_catalyst_ids)
        pruned_catalysts = _delete_approved_by_ids(
            db, "catalyst_scenario", "scenario_id", stale_cat_ids
        )

    db.commit()
    return {
        "approved_estimates": estimate_count,
        "approved_catalysts": catalyst_count,
        "pruned_estimates": pruned_estimates,
        "pruned_catalysts": pruned_catalysts,
    }


def sync_capital_snapshots(db: Session, timeout: int = 30) -> dict[str, Any]:
    ensure_valuation_tables(db)
    now = datetime.now().isoformat(timespec="seconds")
    today_iso = taipei_today().isoformat()
    dedup: dict[tuple[str, str], dict[str, Any]] = {}
    errors: list[str] = []
    skipped_tdr_or_non_common = 0
    sources = [
        ("TWSE OpenAPI", TWSE_CAPITAL_URL),
        ("TPEx OpenAPI", TPEX_CAPITAL_URL),
    ]
    for source_name, url in sources:
        try:
            response = requests.get(
                url,
                timeout=timeout,
                verify=True,
                headers={"User-Agent": "twn-stock-market-analysis/1.0"},
            )
            response.raise_for_status()
            payload = response.json()
            for row in payload if isinstance(payload, list) else []:
                if not isinstance(row, dict):
                    continue
                if source_name.startswith("TWSE"):
                    sid = str(row.get("公司代號") or "").strip()
                    shares = row.get("已發行普通股數或TDR原股發行股數")
                    snapshot_date = _roc_date(row.get("出表日期"))
                    industry_code = str(row.get("產業別") or "").strip()
                else:
                    sid = str(row.get("SecuritiesCompanyCode") or row.get("公司代號") or "").strip()
                    shares = row.get("IssueShares")
                    snapshot_date = _roc_date(row.get("Date"))
                    industry_code = str(row.get("SecuritiesIndustryCode") or row.get("產業別") or "").strip()
                if not _is_common_stock_4digit(sid) or industry_code == "91":
                    skipped_tdr_or_non_common += 1
                    continue
                share_value = _safe_pos_float(str(shares).replace(",", "")) if shares is not None else None
                if share_value is None:
                    continue
                snap_iso = _valid_iso_date(snapshot_date) or today_iso
                dedup[(snap_iso, sid)] = {
                    "date": snap_iso,
                    "stock_id": sid,
                    "issued_common_shares": share_value,
                    "diluted_shares": share_value,
                    "source_name": source_name,
                    "source_url": url,
                    "updated_at": now,
                }
        except Exception as exc:
            errors.append(f"{source_name}: {str(exc)[:160]}")
    parsed = list(dedup.values())
    if parsed:
        upsert_many(
            db,
            """
            INSERT INTO stock_capital_snapshot(
              date, stock_id, issued_common_shares, diluted_shares,
              source_name, source_url, updated_at
            ) VALUES(
              :date, :stock_id, :issued_common_shares, :diluted_shares,
              :source_name, :source_url, :updated_at
            )
            ON CONFLICT(date, stock_id) DO UPDATE SET
              issued_common_shares=excluded.issued_common_shares,
              diluted_shares=excluded.diluted_shares,
              source_name=excluded.source_name, source_url=excluded.source_url,
              updated_at=excluded.updated_at
            """,
            parsed,
            commit=True,
        )
    return {
        "rows": len(parsed),
        "errors": errors,
        "skipped_tdr_or_non_common": skipped_tdr_or_non_common,
    }


def sync_daily_market_valuation(
    db: Session,
    as_of: date | None = None,
    timeout: int = 30,
) -> dict[str, Any]:
    """Fail-soft sync of official TWSE/TPEx daily PE, PB, and dividend yield."""
    ensure_valuation_tables(db)
    now = datetime.now().isoformat(timespec="seconds")
    fallback_iso = (as_of or taipei_today()).isoformat()
    dedup: dict[tuple[str, str], dict[str, Any]] = {}
    errors: list[str] = []
    twse_rows = 0
    tpex_rows = 0

    exchanges = [
        (
            "twse_openapi",
            TWSE_MARKET_VALUATION_URL,
            ("Code", "公司代號", "證券代號"),
            ("Date", "日期"),
            ("PEratio", "本益比"),
            ("PBratio", "股價淨值比"),
            ("DividendYield", "殖利率(%)", "殖利率"),
            ("DividendYear", "股利年度"),
            ("FiscalYQ", "財報年/季"),
        ),
        (
            "tpex_openapi",
            TPEX_MARKET_VALUATION_URL,
            ("SecuritiesCompanyCode", "公司代號", "Code"),
            ("Date", "日期"),
            ("PriceEarningRatio", "本益比"),
            ("PriceBookRatio", "股價淨值比"),
            ("YieldRatio", "殖利率(%)", "殖利率"),
            ("DividendYear", "股利年度"),
            ("FiscalYQ", "財報年/季"),
        ),
    ]
    for source_name, url, sid_keys, date_keys, pe_keys, pb_keys, yld_keys, dy_keys, fyq_keys in exchanges:
        try:
            response = requests.get(
                url,
                timeout=timeout,
                verify=True,
                headers={"User-Agent": "twn-stock-market-analysis/1.0"},
            )
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, list):
                raise ValueError("unexpected non-list market valuation payload")
            parsed_for_exchange = 0
            for row in payload:
                if not isinstance(row, dict):
                    continue
                sid = str(_first_present(row, sid_keys) or "").strip()
                if not _is_common_stock_4digit(sid):
                    continue
                official_pe = _parse_optional_metric(_first_present(row, pe_keys), allow_zero=False)
                pb_ratio = _parse_optional_metric(_first_present(row, pb_keys), allow_zero=False)
                dividend_yield = _parse_optional_metric(_first_present(row, yld_keys), allow_zero=True)
                if official_pe is None and pb_ratio is None and dividend_yield is None:
                    continue
                raw_date = _first_present(row, date_keys)
                row_date = _valid_iso_date(_roc_date(raw_date)) or fallback_iso
                div_year = _parse_optional_dividend_year(_first_present(row, dy_keys))
                fiscal_yq_raw = _first_present(row, fyq_keys)
                fiscal_yq = str(fiscal_yq_raw).strip() if fiscal_yq_raw is not None else None
                if fiscal_yq == "":
                    fiscal_yq = None
                dedup[(row_date, sid)] = {
                    "date": row_date,
                    "stock_id": sid,
                    "official_pe": official_pe,
                    "pb_ratio": pb_ratio,
                    "dividend_yield": dividend_yield,
                    "dividend_year": div_year,
                    "fiscal_yq": fiscal_yq,
                    "source": source_name,
                    "updated_at": now,
                }
                parsed_for_exchange += 1
            if source_name == "twse_openapi":
                twse_rows = parsed_for_exchange
            else:
                tpex_rows = parsed_for_exchange
        except Exception as exc:
            errors.append(f"{source_name}: {str(exc)[:160]}")

    rows = list(dedup.values())
    if rows:
        upsert_many(
            db,
            """
            INSERT INTO daily_market_valuation(
              date, stock_id, official_pe, pb_ratio, dividend_yield,
              dividend_year, fiscal_yq, source, updated_at
            ) VALUES(
              :date, :stock_id, :official_pe, :pb_ratio, :dividend_yield,
              :dividend_year, :fiscal_yq, :source, :updated_at
            )
            ON CONFLICT(date, stock_id) DO UPDATE SET
              official_pe=excluded.official_pe,
              pb_ratio=excluded.pb_ratio,
              dividend_yield=excluded.dividend_yield,
              dividend_year=COALESCE(excluded.dividend_year, daily_market_valuation.dividend_year),
              fiscal_yq=COALESCE(excluded.fiscal_yq, daily_market_valuation.fiscal_yq),
              source=excluded.source,
              updated_at=excluded.updated_at
            """,
            rows,
            commit=True,
        )
    return {
        "rows": len(rows),
        "twse_rows": twse_rows,
        "tpex_rows": tpex_rows,
        "errors": errors,
    }


def latest_daily_market_valuation_map(
    db: Session,
    as_of: date | None = None,
) -> dict[str, dict[str, Any]]:
    """Read-only, PIT-safe lookup of latest official PE/PB/dividend yield per stock."""
    cols = table_columns(db, "daily_market_valuation")
    if not {"date", "stock_id"} <= cols:
        return {}
    pe_expr = "d.official_pe" if "official_pe" in cols else "NULL"
    pb_expr = "d.pb_ratio" if "pb_ratio" in cols else "NULL"
    yld_expr = "d.dividend_yield" if "dividend_yield" in cols else "NULL"
    dy_expr = "d.dividend_year" if "dividend_year" in cols else "NULL"
    fyq_expr = "d.fiscal_yq" if "fiscal_yq" in cols else "NULL"
    src_expr = "d.source" if "source" in cols else "NULL"
    date_filter = "AND date <= :d" if as_of is not None else ""
    params: dict[str, Any] = {"d": as_of.isoformat()} if as_of is not None else {}
    rows = db.execute(
        text(
            f"""
            SELECT d.stock_id, d.date, {pe_expr}, {pb_expr}, {yld_expr}, {dy_expr}, {fyq_expr}, {src_expr}
            FROM daily_market_valuation d
            JOIN (
              SELECT stock_id, MAX(date) AS max_date
              FROM daily_market_valuation
              WHERE date IS NOT NULL
                AND date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*'
                {date_filter}
              GROUP BY stock_id
            ) latest ON latest.stock_id = d.stock_id AND latest.max_date = d.date
            """
        ),
        params,
    ).fetchall()
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not row or not row[0]:
            continue
        sid = str(row[0]).strip()
        pe_val = _parse_optional_metric(row[2], allow_zero=False)
        pb_val = _parse_optional_metric(row[3], allow_zero=False)
        yld_val = _parse_optional_metric(row[4], allow_zero=True)
        out[sid] = {
            "date": str(row[1])[:10] if row[1] else None,
            "official_pe": pe_val,
            "pb_ratio": pb_val,
            "dividend_yield": yld_val,
            "dividend_year": _parse_optional_dividend_year(row[5]),
            "fiscal_yq": str(row[6]).strip() if row[6] else None,
            "source": str(row[7]).strip() if row[7] else None,
        }
    return out


def latest_daily_market_valuation(
    db: Session,
    stock_id: str,
    as_of: date | None = None,
) -> dict[str, Any] | None:
    cols = table_columns(db, "daily_market_valuation")
    if not {"date", "stock_id"} <= cols:
        return None
    pe_expr = "official_pe" if "official_pe" in cols else "NULL"
    pb_expr = "pb_ratio" if "pb_ratio" in cols else "NULL"
    yld_expr = "dividend_yield" if "dividend_yield" in cols else "NULL"
    dy_expr = "dividend_year" if "dividend_year" in cols else "NULL"
    fyq_expr = "fiscal_yq" if "fiscal_yq" in cols else "NULL"
    src_expr = "source" if "source" in cols else "NULL"
    date_filter = "AND date <= :d" if as_of is not None else ""
    params: dict[str, Any] = {"sid": str(stock_id)}
    if as_of is not None:
        params["d"] = as_of.isoformat()
    row = db.execute(
        text(
            f"""
            SELECT date, {pe_expr}, {pb_expr}, {yld_expr}, {dy_expr}, {fyq_expr}, {src_expr}
            FROM daily_market_valuation
            WHERE stock_id = :sid
              AND date IS NOT NULL
              AND date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*'
              {date_filter}
            ORDER BY date DESC
            LIMIT 1
            """
        ),
        params,
    ).fetchone()
    if not row:
        return None
    return {
        "date": str(row[0])[:10] if row[0] else None,
        "official_pe": _parse_optional_metric(row[1], allow_zero=False),
        "pb_ratio": _parse_optional_metric(row[2], allow_zero=False),
        "dividend_yield": _parse_optional_metric(row[3], allow_zero=True),
        "dividend_year": _parse_optional_dividend_year(row[4]),
        "fiscal_yq": str(row[5]).strip() if row[5] else None,
        "source": str(row[6]).strip() if row[6] else None,
    }


def approved_catalyst_stock_ids(
    db: Session,
    as_of: date | None = None,
) -> set[str]:
    """Read-only, PIT-safe set of stock_ids with at least one approved catalyst scenario."""
    cols = table_columns(db, "catalyst_scenario")
    if not {"stock_id", "review_status"} <= cols:
        return set()
    has_pub = "published_at" in cols
    if as_of is not None and has_pub:
        rows = db.execute(
            text(
                """
                SELECT DISTINCT stock_id
                FROM catalyst_scenario
                WHERE review_status = 'approved'
                  AND (
                    published_at IS NULL
                    OR TRIM(published_at) = ''
                    OR (
                      substr(published_at, 1, 10) GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                      AND substr(published_at, 1, 10) <= :as_of
                    )
                  )
                """
            ),
            {"as_of": as_of.isoformat()},
        ).fetchall()
    else:
        rows = db.execute(
            text(
                """
                SELECT DISTINCT stock_id
                FROM catalyst_scenario
                WHERE review_status = 'approved'
                """
            )
        ).fetchall()
    return {str(r[0]).strip() for r in rows if r and r[0]}


def convertible_dilution_map(
    db: Session,
    as_of: date | None = None,
    *,
    stock_id: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Read-only, PIT-safe map of active unmatured convertible bond dilution metadata."""
    cols = table_columns(db, "convertible_bond_snapshot")
    if not {"date", "stock_id"} <= cols:
        return {}
    ref_iso = (as_of or taipei_today()).isoformat()
    bond_code_expr = "c.bond_code" if "bond_code" in cols else "''"
    short_name_expr = "c.short_name" if "short_name" in cols else "NULL"
    out_expr = "c.outstanding_amount" if "outstanding_amount" in cols else "NULL"
    issue_expr = "c.issue_amount" if "issue_amount" in cols else "NULL"
    conv_expr = "c.conversion_price" if "conversion_price" in cols else "NULL"
    mat_expr = "c.maturity_date" if "maturity_date" in cols else "NULL"
    status_expr = "c.listing_status" if "listing_status" in cols else "NULL"
    date_filter = "AND date <= :as_of" if as_of is not None else ""
    sid_filter_inner = "AND stock_id = :sid" if stock_id is not None else ""
    sid_filter_outer = "AND c.stock_id = :sid" if stock_id is not None else ""
    params: dict[str, Any] = {}
    if as_of is not None:
        params["as_of"] = as_of.isoformat()
    if stock_id is not None:
        params["sid"] = str(stock_id)
    rows = db.execute(
        text(
            f"""
            SELECT c.stock_id, {bond_code_expr}, {short_name_expr}, {out_expr},
                   {issue_expr}, {conv_expr}, {mat_expr}, {status_expr}
            FROM convertible_bond_snapshot c
            JOIN (
              SELECT stock_id, MAX(date) AS max_date
              FROM convertible_bond_snapshot
              WHERE date IS NOT NULL
                AND date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*'
                {date_filter}
                {sid_filter_inner}
              GROUP BY stock_id
            ) latest ON latest.stock_id = c.stock_id AND latest.max_date = c.date
            WHERE 1=1 {sid_filter_outer}
            ORDER BY c.stock_id, {bond_code_expr}
            """
        ),
        params,
    ).fetchall()
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        if not row or not row[0]:
            continue
        sid = str(row[0]).strip()
        listing_status = str(row[7] or "").strip()
        if listing_status in _CB_INACTIVE_STATUSES:
            continue
        maturity_iso = _valid_iso_date(row[6])
        if maturity_iso is not None and maturity_iso < ref_iso:
            continue
        out_amt = _safe_finite_float(row[3])
        issue_amt = _safe_finite_float(row[4])
        effective_amt = out_amt if out_amt is not None else issue_amt
        if effective_amt is None or effective_amt <= 0.0:
            continue
        conv_px = _safe_pos_float(row[5])
        grouped.setdefault(sid, []).append(
            {
                "bond_code": str(row[1] or "").strip(),
                "short_name": str(row[2]).strip() if row[2] else None,
                "outstanding_amount": round(effective_amt, 2),
                "conversion_price": round(conv_px, 4) if conv_px is not None else None,
                "maturity_date": maturity_iso,
            }
        )
    out: dict[str, dict[str, Any]] = {}
    for sid, bonds in grouped.items():
        total_out = sum(float(b["outstanding_amount"]) for b in bonds)
        est_shares = 0.0
        for b in bonds:
            cpx = b.get("conversion_price")
            if cpx is not None and cpx > 0:
                shares_b = float(b["outstanding_amount"]) / float(cpx)
                if math.isfinite(shares_b) and shares_b > 0:
                    est_shares += shares_b
        out[sid] = {
            "convertible_dilution_possible": True,
            "active_convertible_bonds": len(bonds),
            "convertible_bonds_outstanding_ntd": round(total_out, 2) if math.isfinite(total_out) else 0.0,
            "estimated_cb_conversion_shares": round(est_shares, 2) if math.isfinite(est_shares) else 0.0,
            "convertible_bonds": bonds,
        }
    return out


def discover_forward_eps_candidates(db: Session, timeout: int = 20) -> dict[str, Any]:
    """Discover public forward-EPS headlines; every result remains pending."""
    ensure_valuation_tables(db)
    today = taipei_today()
    target_year = today.year + 1
    queries = [
        f'台股 {target_year}年 EPS 預估 券商',
        f'台股 {target_year} EPS 上修 法人',
    ]
    stock_rows = db.execute(text("SELECT stock_id, name FROM stock_basic")).fetchall()
    stock_names = [(str(row[0]), str(row[1] or "").strip()) for row in stock_rows if row and row[0]]
    discovered = 0
    skipped = 0
    errors: list[str] = []
    now = datetime.now().isoformat(timespec="seconds")
    for query in queries:
        url = f"https://news.google.com/rss/search?q={quote_plus(query)}&hl=zh-TW&gl=TW&ceid=TW:zh-Hant"
        try:
            response = requests.get(url, timeout=timeout, headers={"User-Agent": "twn-stock-market-analysis/1.0"})
            response.raise_for_status()
            root = ET.fromstring(response.content)
        except Exception as exc:
            errors.append(str(exc)[:180])
            continue
        for item in root.findall(".//item"):
            title = str(item.findtext("title") or "").strip()
            description = re.sub(r"<[^>]+>", " ", str(item.findtext("description") or ""))
            content = f"{title} {description}"
            institution = next((normalized for alias, normalized in INSTITUTION_ALIASES.items() if alias in content), "")
            if not institution:
                skipped += 1
                continue
            stock_id = _extract_candidate_stock_id(content, stock_names)
            year_match = re.search(r"(20\d{2})\s*年?[^。；;]{0,35}?EPS[^\d-]{0,8}(-?\d+(?:\.\d+)?)", content, re.I)
            if not stock_id or not year_match:
                skipped += 1
                continue
            year = int(year_match.group(1))
            eps = float(year_match.group(2))
            if year < today.year or eps <= 0 or eps > 1000:
                skipped += 1
                continue
            source_url = str(item.findtext("link") or "").strip()
            published_raw = str(item.findtext("pubDate") or "")
            try:
                published_at = parsedate_to_datetime(published_raw).date().isoformat()
            except Exception:
                published_at = today.isoformat()
            duplicate = db.execute(
                text(
                    """
                    SELECT 1 FROM forward_eps_estimate
                    WHERE stock_id=:sid AND target_year=:year AND institution=:institution
                      AND ABS(eps-:eps)<0.0001
                    LIMIT 1
                    """
                ),
                {"sid": stock_id, "year": year, "institution": institution, "eps": eps},
            ).fetchone()
            if duplicate:
                skipped += 1
                continue
            digest = hashlib.sha256(f"{stock_id}|{year}|{institution}|{eps}|{source_url}".encode()).hexdigest()[:20]
            db.execute(
                text(
                    """
                    INSERT INTO forward_eps_estimate(
                      estimate_id,stock_id,target_year,eps,institution,source_url,source_title,
                      published_at,discovered_at,review_status,notes,updated_at
                    ) VALUES(:id,:sid,:year,:eps,:institution,:url,:title,:published,:now,'pending',:notes,:now)
                    ON CONFLICT(estimate_id) DO NOTHING
                    """
                ),
                {
                    "id": f"discovery-{digest}",
                    "sid": stock_id,
                    "year": year,
                    "eps": eps,
                    "institution": institution,
                    "url": source_url,
                    "title": title,
                    "published": published_at,
                    "now": now,
                    "notes": "自動發現候選；需人工開啟來源核對股票、年度、機構與EPS後才可核准。",
                },
            )
            discovered += 1
    db.commit()
    return {"discovered": discovered, "skipped": skipped, "errors": errors, "review_status": "pending"}


def _safe_pos_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool) or (type(value).__module__ == "numpy" and type(value).__name__ in ("bool", "bool_")):
        return None
    try:
        fv = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return fv if (math.isfinite(fv) and fv > 0.0) else None


def _eligible_consensus_years(as_of: date) -> list[int]:
    """Q1-Q3 allow current fiscal year and next fiscal year; Q4 focuses on next year."""
    return [as_of.year, as_of.year + 1] if as_of.month <= 9 else [as_of.year + 1]


def _build_consensus_payload(
    target_year: int,
    rows: list[Any],
    *,
    as_of: date | None = None,
) -> dict[str, Any] | None:
    latest_by_institution: dict[str, tuple[tuple[str, str], Any, float]] = {}
    for row in rows:
        institution = str(row[3] or "").strip()
        if not institution:
            continue
        eps_val = _safe_pos_float(row[2])
        if eps_val is None:
            continue
        rank_key = (str(row[6] or ""), str(row[0] or ""))
        prev = latest_by_institution.get(institution)
        if prev is None or rank_key > prev[0]:
            latest_by_institution[institution] = (rank_key, row, eps_val)
    valid_entries = sorted(latest_by_institution.items(), key=lambda kv: kv[0])
    if not valid_entries:
        return None
    values = [eps_val for _, (_, _, eps_val) in valid_entries]
    sorted_vals = sorted(values)
    n_vals = len(sorted_vals)
    mid = n_vals // 2
    if n_vals % 2 == 1:
        med = sorted_vals[mid]
    else:
        med = sorted_vals[mid - 1] / 2.0 + sorted_vals[mid] / 2.0
    if not math.isfinite(med) or med <= 0.0:
        return None
    sources = [
        {
            "estimate_id": row[0],
            "institution": institution,
            "eps": eps_val,
            "url": row[4],
            "title": row[5],
            "published_at": row[6],
            "notes": row[7],
        }
        for institution, (_, row, eps_val) in valid_entries
    ]
    if as_of is not None:
        horizon_years_ahead: int | None = int(target_year) - int(as_of.year)
        if target_year == as_of.year:
            horizon_type = "current_year"
            horizon_label = f"{target_year} 當年共識"
        else:
            horizon_type = "next_year"
            horizon_label = f"{target_year} 次年共識"
        forward_mismatch = bool(target_year > as_of.year)
    else:
        horizon_years_ahead = None
        horizon_type = "next_year"
        horizon_label = f"{target_year} 年度共識"
        forward_mismatch = False
    return {
        "target_year": target_year,
        "target_period": str(target_year),
        "horizon_years_ahead": horizon_years_ahead,
        "horizon_type": horizon_type,
        "horizon_label": horizon_label,
        "forward_consensus_vs_ttm_multiple": forward_mismatch,
        "median_eps": round(med, 4),
        "low_eps": round(sorted_vals[0], 4),
        "high_eps": round(sorted_vals[-1], 4),
        "source_count": n_vals,
        "is_recommended": n_vals >= 3,
        "confidence": "medium" if n_vals >= 3 else "reference_only",
        "latest_published_at": max(str(row[6]) for _, (_, row, _) in valid_entries),
        "sources": sources,
        "alternate_horizons": [],
    }


def _select_consensus_horizon(
    as_of: date,
    by_year_rows: dict[int, list[Any]],
) -> dict[str, Any] | None:
    eligible_years = _eligible_consensus_years(as_of)
    candidates: list[dict[str, Any]] = []
    for yr in eligible_years:
        yr_rows = by_year_rows.get(yr)
        if not yr_rows:
            continue
        payload = _build_consensus_payload(yr, yr_rows, as_of=as_of)
        if payload is not None:
            candidates.append(payload)
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]

    def _priority(item: dict[str, Any]) -> tuple[int, int, int]:
        is_rec = 1 if item.get("is_recommended") else 0
        # Recommended (>=3) beats reference-only. When both are recommended in
        # Q1-Q3, prefer current fiscal year (as_of.year) to reduce forward-vs-TTM
        # multiple distortion; when neither is recommended, prefer higher source_count.
        if is_rec:
            is_curr = 1 if int(item["target_year"]) == as_of.year else 0
            return (1, is_curr, int(item.get("source_count") or 0))
        is_curr = 1 if int(item["target_year"]) == as_of.year else 0
        return (0, int(item.get("source_count") or 0), is_curr)

    chosen = max(candidates, key=_priority)
    chosen["alternate_horizons"] = [
        {
            "target_year": c["target_year"],
            "target_period": c["target_period"],
            "horizon_type": c["horizon_type"],
            "horizon_label": c["horizon_label"],
            "median_eps": c["median_eps"],
            "low_eps": c["low_eps"],
            "high_eps": c["high_eps"],
            "source_count": c["source_count"],
            "is_recommended": c["is_recommended"],
        }
        for c in candidates
        if c["target_year"] != chosen["target_year"]
    ]
    return chosen


def approved_consensus_map(db: Session, as_of: date | None = None) -> dict[str, dict[str, Any]]:
    """Preload all approved forward-EPS consensus payloads in one query for batch snapshots."""
    if not table_columns(db, "forward_eps_estimate"):
        return {}
    as_of = as_of or taipei_today()
    eligible_years = _eligible_consensus_years(as_of)
    cutoff = as_of - timedelta(days=180)
    year_placeholders = ",".join(f":y{i}" for i in range(len(eligible_years)))
    params: dict[str, Any] = {
        "cutoff": cutoff.isoformat(),
        "as_of": as_of.isoformat(),
        **{f"y{i}": yr for i, yr in enumerate(eligible_years)},
    }
    rows = db.execute(
        text(
            f"""
            SELECT stock_id, estimate_id, target_year, eps, institution, source_url, source_title,
                   published_at, notes
            FROM forward_eps_estimate
            WHERE target_year IN ({year_placeholders})
              AND review_status='approved'
              AND substr(published_at, 1, 10) BETWEEN :cutoff AND :as_of
            ORDER BY stock_id, target_year, TRIM(institution), published_at DESC, estimate_id DESC
            """
        ),
        params,
    ).fetchall()
    grouped: dict[str, dict[int, list[Any]]] = {}
    for row in rows:
        if not row or not row[0] or row[2] is None:
            continue
        try:
            yr = int(row[2])
        except (TypeError, ValueError):
            continue
        grouped.setdefault(str(row[0]), {}).setdefault(yr, []).append(row[1:])
    out: dict[str, dict[str, Any]] = {}
    for sid, by_year_rows in grouped.items():
        payload = _select_consensus_horizon(as_of, by_year_rows)
        if payload is not None:
            out[sid] = payload
    return out


def approved_consensus(db: Session, stock_id: str, as_of: date | None = None) -> dict[str, Any] | None:
    if not table_columns(db, "forward_eps_estimate"):
        return None
    as_of = as_of or taipei_today()
    eligible_years = _eligible_consensus_years(as_of)
    cutoff = as_of - timedelta(days=180)
    year_placeholders = ",".join(f":y{i}" for i in range(len(eligible_years)))
    params: dict[str, Any] = {
        "sid": stock_id,
        "cutoff": cutoff.isoformat(),
        "as_of": as_of.isoformat(),
        **{f"y{i}": yr for i, yr in enumerate(eligible_years)},
    }
    rows = db.execute(
        text(
            f"""
            SELECT estimate_id, target_year, eps, institution, source_url, source_title,
                   published_at, notes
            FROM forward_eps_estimate
            WHERE stock_id=:sid AND target_year IN ({year_placeholders})
              AND review_status='approved'
              AND substr(published_at, 1, 10) BETWEEN :cutoff AND :as_of
            ORDER BY target_year, TRIM(institution), published_at DESC, estimate_id DESC
            """
        ),
        params,
    ).fetchall()
    by_year_rows: dict[int, list[Any]] = {}
    for row in rows:
        if not row or row[1] is None:
            continue
        try:
            yr = int(row[1])
        except (TypeError, ValueError):
            continue
        by_year_rows.setdefault(yr, []).append(row)
    return _select_consensus_horizon(as_of, by_year_rows)


def _build_capital_payload(
    row: Any,
    cb_info: dict[str, Any] | None,
) -> dict[str, Any] | None:
    issued = _safe_pos_float(row[1])
    diluted = _safe_pos_float(row[2])
    if diluted is None:
        diluted = issued
    if issued is None and diluted is None:
        return None
    issued_val = issued if issued is not None else diluted
    diluted_val = diluted if diluted is not None else issued
    est_cb_shares = float(cb_info["estimated_cb_conversion_shares"]) if cb_info else 0.0
    est_cb_pct: float | None = None
    if issued_val and issued_val > 0 and est_cb_shares > 0:
        raw_pct = (est_cb_shares / issued_val) * 100.0
        if math.isfinite(raw_pct):
            est_cb_pct = round(raw_pct, 2)
    return {
        "date": row[0],
        "issued_common_shares": issued_val,
        "diluted_shares": diluted_val,
        "source_name": row[3],
        "source_url": row[4],
        "convertible_dilution_possible": bool(cb_info and cb_info.get("convertible_dilution_possible")),
        "active_convertible_bonds": int(cb_info["active_convertible_bonds"]) if cb_info else 0,
        "convertible_bonds_outstanding_ntd": float(cb_info["convertible_bonds_outstanding_ntd"]) if cb_info else 0.0,
        "estimated_cb_conversion_shares": est_cb_shares,
        "estimated_cb_dilution_pct": est_cb_pct,
        "convertible_bonds": list(cb_info["convertible_bonds"]) if cb_info else [],
    }


def latest_capital_map(db: Session, as_of: date | None = None) -> dict[str, dict[str, Any]]:
    """Preload latest capital + convertible bond dilution payload for all stocks in one pass."""
    if not table_columns(db, "stock_capital_snapshot"):
        return {}
    date_filter = "AND substr(date, 1, 10) <= :d" if as_of is not None else ""
    params: dict[str, Any] = {}
    if as_of is not None:
        params["d"] = as_of.isoformat()
    rows = db.execute(
        text(
            f"""
            SELECT stock_id, date, issued_common_shares, diluted_shares, source_name, source_url
            FROM stock_capital_snapshot
            WHERE date IS NOT NULL
              AND date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*'
              {date_filter}
              AND (
                (typeof(diluted_shares) IN ('integer', 'real') AND diluted_shares > 0 AND diluted_shares < 9e999)
                OR (typeof(issued_common_shares) IN ('integer', 'real') AND issued_common_shares > 0 AND issued_common_shares < 9e999)
              )
            ORDER BY stock_id, date DESC
            """
        ),
        params,
    ).fetchall()
    cb_map = convertible_dilution_map(db, as_of=as_of)
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not row or not row[0]:
            continue
        sid = str(row[0]).strip()
        if not sid or sid in out:
            continue
        payload = _build_capital_payload(row[1:], cb_map.get(sid))
        if payload is not None:
            out[sid] = payload
    return out


def latest_capital(db: Session, stock_id: str, as_of: date | None = None) -> dict[str, Any] | None:
    if not table_columns(db, "stock_capital_snapshot"):
        return None
    date_filter = "AND substr(date, 1, 10) <= :d" if as_of is not None else ""
    params: dict[str, Any] = {"sid": stock_id}
    if as_of is not None:
        params["d"] = as_of.isoformat()
    rows = db.execute(
        text(
            f"""
            SELECT date, issued_common_shares, diluted_shares, source_name, source_url
            FROM stock_capital_snapshot
            WHERE stock_id=:sid
              AND date IS NOT NULL
              AND date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*'
              {date_filter}
              AND (
                (typeof(diluted_shares) IN ('integer', 'real') AND diluted_shares > 0 AND diluted_shares < 9e999)
                OR (typeof(issued_common_shares) IN ('integer', 'real') AND issued_common_shares > 0 AND issued_common_shares < 9e999)
              )
            ORDER BY date DESC
            """
        ),
        params,
    ).fetchall()
    cb_info = convertible_dilution_map(db, as_of=as_of, stock_id=stock_id).get(str(stock_id))
    for row in rows:
        payload = _build_capital_payload(row, cb_info)
        if payload is not None:
            return payload
    return None


def _safe_finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool) or (
        type(value).__name__ in ("bool", "bool_") and getattr(type(value), "__module__", "") == "numpy"
    ):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return out if math.isfinite(out) else None


def _format_catalyst_scenario_row(row: Any) -> dict[str, Any]:
    item = dict(row._mapping)
    shares = _safe_finite_float(item.get("diluted_shares")) or 0.0
    asp = _safe_finite_float(item.get("asp")) or 0.0
    fx_rate = _safe_finite_float(item.get("fx_rate")) or 0.0
    attribution = _safe_finite_float(item.get("attribution_ratio")) or 0.0
    net_margin = _safe_finite_float(item.get("net_margin")) or 0.0
    for num_key in (
        "diluted_shares",
        "asp",
        "fx_rate",
        "attribution_ratio",
        "net_margin",
        "units_low",
        "units_base",
        "units_high",
    ):
        if num_key in item:
            item[num_key] = _safe_finite_float(item.get(num_key))
    raw_mult = asp * fx_rate * attribution * net_margin
    multiplier = raw_mult if math.isfinite(raw_mult) else None
    cases = {}
    for case in ("low", "base", "high"):
        units = _safe_finite_float(item.get(f"units_{case}")) or 0.0
        raw_rev = units * asp * fx_rate * attribution
        rev_val = round(raw_rev, 2) if math.isfinite(raw_rev) else None
        eps_val: float | None = None
        if shares > 0.0 and multiplier is not None:
            raw_eps = (units * multiplier) / shares
            if math.isfinite(raw_eps):
                eps_val = round(raw_eps, 4)
        cases[case] = {
            "units": units,
            "incremental_revenue": rev_val,
            "incremental_eps": eps_val,
        }
    item["cases"] = cases
    item["warning"] = "研究情境，非公司財測；不影響自動推薦估值。"
    return item


def approved_catalysts_map(
    db: Session,
    as_of: date | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Preload all approved catalyst scenario payloads grouped by stock_id."""
    cols = table_columns(db, "catalyst_scenario")
    if not {"stock_id", "review_status"} <= cols:
        return {}
    has_pub = "published_at" in cols
    order_clause = (
        "ORDER BY stock_id, published_at DESC, scenario_id"
        if has_pub and "scenario_id" in cols
        else ("ORDER BY stock_id, published_at DESC" if has_pub else "ORDER BY stock_id")
    )
    params: dict[str, Any] = {}
    if as_of is not None and has_pub:
        as_of_d = as_of.date() if isinstance(as_of, datetime) else as_of
        params["as_of"] = as_of_d.isoformat()
        rows = db.execute(
            text(
                f"""
                SELECT * FROM catalyst_scenario
                WHERE review_status='approved'
                  AND (
                    published_at IS NULL
                    OR TRIM(published_at) = ''
                    OR (
                      substr(published_at, 1, 10) GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                      AND substr(published_at, 1, 10) <= :as_of
                    )
                  )
                {order_clause}
                """
            ),
            params,
        ).fetchall()
    else:
        rows = db.execute(
            text(
                f"""
                SELECT * FROM catalyst_scenario
                WHERE review_status='approved'
                {order_clause}
                """
            ),
            params,
        ).fetchall()
    out: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        item = _format_catalyst_scenario_row(row)
        sid = str(item.get("stock_id") or "").strip()
        if sid:
            out.setdefault(sid, []).append(item)
    return out


def catalyst_scenarios(
    db: Session,
    stock_id: str,
    as_of: date | None = None,
) -> list[dict[str, Any]]:
    cols = table_columns(db, "catalyst_scenario")
    if not {"stock_id", "review_status"} <= cols:
        return []
    has_pub = "published_at" in cols
    order_clause = (
        "ORDER BY published_at DESC, scenario_id"
        if has_pub and "scenario_id" in cols
        else ("ORDER BY published_at DESC" if has_pub else "")
    )
    params: dict[str, Any] = {"sid": stock_id}
    if as_of is not None and has_pub:
        as_of_d = as_of.date() if isinstance(as_of, datetime) else as_of
        params["as_of"] = as_of_d.isoformat()
        rows = db.execute(
            text(
                f"""
                SELECT * FROM catalyst_scenario
                WHERE stock_id=:sid AND review_status='approved'
                  AND (
                    published_at IS NULL
                    OR TRIM(published_at) = ''
                    OR (
                      substr(published_at, 1, 10) GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                      AND substr(published_at, 1, 10) <= :as_of
                    )
                  )
                {order_clause}
                """
            ),
            params,
        ).fetchall()
    else:
        rows = db.execute(
            text(
                f"""
                SELECT * FROM catalyst_scenario
                WHERE stock_id=:sid AND review_status='approved'
                {order_clause}
                """
            ),
            params,
        ).fetchall()
    return [_format_catalyst_scenario_row(row) for row in rows]


def valuation_review_queue(db: Session) -> dict[str, Any]:
    if not table_columns(db, "forward_eps_estimate"):
        return {
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "count": 0,
            "items": [],
        }
    rows = db.execute(
        text(
            """
            SELECT estimate_id, stock_id, target_year, eps, institution, source_url,
                   source_title, published_at, discovered_at, notes
            FROM forward_eps_estimate WHERE review_status='pending'
            ORDER BY discovered_at DESC LIMIT 500
            """
        )
    ).fetchall()
    items: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row._mapping)
        for key, val in list(item.items()):
            if isinstance(val, float) and not math.isfinite(val):
                item[key] = None
        if "eps" in item:
            item["eps"] = _safe_finite_float(item.get("eps"))
        items.append(item)
    return {"generated_at": datetime.now().isoformat(timespec="seconds"), "count": len(items), "items": items}
