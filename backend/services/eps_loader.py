# backend/services/eps_loader.py - 真實季 EPS 載入（MOPS / FinMind / OpenAPI）
from __future__ import annotations

import io
import math
import re
import time
from datetime import date, datetime, timedelta
from typing import Any

import pandas as pd
import requests
from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.config import get_settings
from backend.services.bulk_write import upsert_many
from backend.services.financial_loader import _pick_eps_from_fs, ensure_financial_tables
from backend.services.sql_compat import FOUR_DIGIT_STOCK_SQL

_MOPS_EPS_URL = "https://mops.twse.com.tw/mops/web/ajax_t163sb04"
OPENAPI_EPS_URLS: tuple[str, ...] = (
    "https://openapi.twse.com.tw/v1/opendata/t187ap06_L_ci",
    "https://openapi.twse.com.tw/v1/opendata/t187ap06_L_basi",
    "https://openapi.twse.com.tw/v1/opendata/t187ap06_L_bd",
    "https://openapi.twse.com.tw/v1/opendata/t187ap06_L_fh",
    "https://openapi.twse.com.tw/v1/opendata/t187ap06_L_ins",
    "https://openapi.twse.com.tw/v1/opendata/t187ap06_L_mim",
    "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap06_O_ci",
    "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap06_O_basi",
    "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap06_O_bd",
    "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap06_O_fh",
    "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap06_O_ins",
    "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap06_O_mim",
)
_QUARTER_END = {1: (3, 31), 2: (6, 30), 3: (9, 30), 4: (12, 31)}
_PROTECT_EXISTING_EPS_PREDICATE = """
  (excluded.source='pe_implied' AND COALESCE(quarterly_eps.source, 'pe_implied') <> 'pe_implied')
  OR (excluded.source='twse_openapi' AND quarterly_eps.source IN ('mops', 'finmind', 'sinotrade'))
"""
_EPS_UPSERT_SQL = f"""
INSERT INTO quarterly_eps(date, stock_id, eps_basic, eps_diluted, source, year, quarter, updated_at)
VALUES(:date, :stock_id, :eps_basic, :eps_diluted, :source, :year, :quarter, :updated_at)
ON CONFLICT(date, stock_id) DO UPDATE SET
  eps_basic=CASE
    WHEN {_PROTECT_EXISTING_EPS_PREDICATE} THEN quarterly_eps.eps_basic
    ELSE excluded.eps_basic
  END,
  eps_diluted=CASE
    WHEN {_PROTECT_EXISTING_EPS_PREDICATE} THEN quarterly_eps.eps_diluted
    ELSE COALESCE(excluded.eps_diluted, quarterly_eps.eps_diluted)
  END,
  source=CASE
    WHEN {_PROTECT_EXISTING_EPS_PREDICATE} THEN quarterly_eps.source
    ELSE excluded.source
  END,
  year=CASE
    WHEN {_PROTECT_EXISTING_EPS_PREDICATE} THEN quarterly_eps.year
    ELSE excluded.year
  END,
  quarter=CASE
    WHEN {_PROTECT_EXISTING_EPS_PREDICATE} THEN quarterly_eps.quarter
    ELSE excluded.quarter
  END,
  updated_at=CASE
    WHEN {_PROTECT_EXISTING_EPS_PREDICATE} THEN quarterly_eps.updated_at
    ELSE excluded.updated_at
  END
"""


def _first_non_empty(row: dict[str, Any], keys: tuple[str, ...]) -> Any:
    """Return the first present, non-blank value without treating numeric 0/0.0 as missing."""
    for key in keys:
        if key not in row or row[key] is None:
            continue
        val = row[key]
        if isinstance(val, str) and val.strip() == "":
            continue
        return val
    return None


def _to_float(v: Any) -> float | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        s = str(v).strip().replace(",", "")
        if s.lower() in {"", "-", "--", "n/a", "na", "nan", "none", "null"}:
            return None
        fv = float(s)
        return fv if math.isfinite(fv) else None
    except Exception:
        return None


def _quarter_end_date(year: int, quarter: int) -> date:
    m, d = _QUARTER_END[quarter]
    return date(year, m, d)


def _roc_year(ad_year: int) -> int:
    return ad_year - 1911


def _mops_session() -> requests.Session:
    sess = requests.Session()
    sess.headers.update(
        {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Referer": "https://mops.twse.com.tw/mops/web/t163sb04",
        }
    )
    try:
        sess.get("https://mops.twse.com.tw/mops/web/index", timeout=20, verify=True)
    except Exception:
        pass
    return sess


def _parse_mops_eps_html(html: str, ad_year: int, quarter: int) -> list[dict[str, Any]]:
    """Parse MOPS t163sb04 HTML table for cumulative EPS per stock."""
    rows: list[dict[str, Any]] = []
    if not html:
        return rows
    try:
        tables = pd.read_html(io.StringIO(html))
    except Exception:
        tables = []
    q_end = _quarter_end_date(ad_year, quarter).isoformat()
    now_s = datetime.now().isoformat(timespec="seconds")
    for tbl in tables:
        if tbl.empty or tbl.shape[1] < 3:
            continue
        cols = [str(c).strip() for c in tbl.columns]
        sid_col = next((i for i, c in enumerate(cols) if "代號" in c or c == "公司代號"), 0)
        disqualified = ("稀釋", "稅前", "停業")
        eps_col = None
        for i, c in enumerate(cols):
            if any(bad in c for bad in disqualified):
                continue
            if "基本每股盈餘" in c:
                eps_col = i
                break
        if eps_col is None:
            for i, c in enumerate(cols):
                if any(bad in c for bad in disqualified):
                    continue
                if "每股盈餘" in c:
                    eps_col = i
                    break
        if eps_col is None:
            continue
        for _, row in tbl.iterrows():
            raw_sid = row.iloc[sid_col]
            if isinstance(raw_sid, bool):
                continue
            if isinstance(raw_sid, float):
                if not math.isfinite(raw_sid) or not raw_sid.is_integer():
                    continue
                sid = str(int(raw_sid))
            else:
                sid = str(raw_sid).strip().strip("\"'").strip()
                sid = re.sub(r"\.0+$", "", sid)
            if not (sid.isascii() and sid.isdigit() and len(sid) == 4) or sid.startswith("91"):
                continue
            eps_cum = _to_float(row.iloc[eps_col])
            if eps_cum is None:
                continue
            rows.append(
                {
                    "date": q_end,
                    "stock_id": sid,
                    "eps_cumulative": eps_cum,
                    "year": ad_year,
                    "quarter": quarter,
                    "source": "mops",
                    "updated_at": now_s,
                }
            )
    return rows


def _cumulative_to_single(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert MOPS cumulative EPS to single-quarter EPS safely across year/quarter boundaries."""
    if not rows:
        return []
    df = pd.DataFrame(rows)
    out: list[dict[str, Any]] = []
    for sid, g in df.groupby("stock_id"):
        g = g.sort_values(["year", "quarter"]).drop_duplicates(subset=["year", "quarter"], keep="last")
        prev_year: int | None = None
        prev_quarter: int | None = None
        prev_cum: float | None = None
        for _, r in g.iterrows():
            year = int(r["year"])
            quarter = int(r["quarter"])
            cum = float(r["eps_cumulative"])
            if quarter == 1:
                single: float | None = cum
            elif prev_year == year and prev_quarter == quarter - 1 and prev_cum is not None:
                single = cum - prev_cum
            else:
                # Missing preceding quarter in the same fiscal year: cannot
                # derive an unambiguous single-quarter EPS without merging
                # multiple quarters or subtracting prior year's Q4.
                single = None
            prev_year = year
            prev_quarter = quarter
            prev_cum = cum
            if single is None or not math.isfinite(single):
                continue
            out.append(
                {
                    "date": r["date"],
                    "stock_id": str(sid),
                    "eps_basic": round(single, 4),
                    "eps_diluted": None,
                    "source": str(r.get("source") or "mops"),
                    "year": year,
                    "quarter": quarter,
                    "updated_at": r["updated_at"],
                }
            )
    return out


def _fetch_mops_quarter(sess: requests.Session, market: str, ad_year: int, quarter: int) -> list[dict[str, Any]]:
    season = f"{quarter:02d}"
    roc = _roc_year(ad_year)
    data = {
        "encodeURIComponent": "1",
        "step": "1",
        "firstin": "1",
        "off": "1",
        "TYPEK": market,
        "year": str(roc),
        "season": season,
    }
    try:
        resp = sess.post(_MOPS_EPS_URL, data=data, timeout=45, verify=True)
        if resp.status_code != 200:
            return []
        return _parse_mops_eps_html(resp.text, ad_year, quarter)
    except Exception:
        return []


def load_real_eps_mops(db: Session, years: int = 5) -> dict[str, Any]:
    from backend.services.scheduled_refresh import taipei_today

    ensure_financial_tables(db)
    end = taipei_today()
    start = end - timedelta(days=365 * years)
    sess = _mops_session()
    cumulative_rows: list[dict[str, Any]] = []
    quarters_hit = 0
    candidate_quarters: list[tuple[int, int]] = []
    for ad_year in range(start.year, end.year + 1):
        for q in range(1, 5):
            q_end = _quarter_end_date(ad_year, q)
            if start <= q_end <= end:
                candidate_quarters.append((ad_year, q))

    consecutive_empty = 0
    circuit_broken = False
    for ad_year, q in reversed(candidate_quarters):
        for market in ("sii", "otc"):
            batch = _fetch_mops_quarter(sess, market, ad_year, q)
            if batch:
                cumulative_rows.extend(batch)
                quarters_hit += 1
                consecutive_empty = 0
            else:
                consecutive_empty += 1
                if consecutive_empty >= 4:
                    circuit_broken = True
                    break
            time.sleep(0.3)
        if circuit_broken:
            break
    single_rows = _cumulative_to_single(cumulative_rows)
    written = upsert_many(db, _EPS_UPSERT_SQL, single_rows) if single_rows else 0
    return {
        "source": "mops",
        "years": years,
        "quarters_hit": quarters_hit,
        "rows_upserted": written,
        "stocks": len({r["stock_id"] for r in single_rows}),
        "status": "unreachable_or_blocked" if (circuit_broken and quarters_hit == 0) else "ok",
    }


def load_real_eps_finmind(db: Session, years: int = 5, sleep_sec: float = 6.5) -> dict[str, Any]:
    """FinMind TaiwanStockFinancialStatements — 600 req/hr free tier."""
    from backend.services.scheduled_refresh import taipei_today

    settings = get_settings()
    token = (settings.finmind_token or "").strip()
    if not token:
        return {"source": "finmind", "rows_upserted": 0, "error": "FINMIND_TOKEN not set"}
    try:
        from FinMind.data import DataLoader
    except Exception:
        return {"source": "finmind", "rows_upserted": 0, "error": "FinMind package not installed"}

    ensure_financial_tables(db)
    end = taipei_today()
    start = end - timedelta(days=365 * years)
    start_s = start.strftime("%Y-%m-%d")
    end_s = end.strftime("%Y-%m-%d")

    sids = [
        str(r[0])
        for r in db.execute(
            text(
                f"""
                SELECT stock_id FROM stock_basic
                WHERE {FOUR_DIGIT_STOCK_SQL}
                ORDER BY stock_id
                """
            )
        ).fetchall()
        if r and r[0]
    ]
    api = DataLoader()
    api.login_by_token(api_token=token)
    all_rows: list[dict[str, Any]] = []
    now_s = datetime.now().isoformat(timespec="seconds")
    done = 0
    written = 0
    for sid in sids:
        try:
            fs = api.taiwan_stock_financial_statement(
                stock_id=sid, start_date=start_s, end_date=end_s
            )
            if fs is None or fs.empty:
                done += 1
                time.sleep(sleep_sec)
                continue
            eps_df = _pick_eps_from_fs(fs)
            for _, r in eps_df.iterrows():
                d = pd.Timestamp(r["date"]).date()
                y = d.year
                q = (d.month - 1) // 3 + 1
                all_rows.append(
                    {
                        "date": d.isoformat(),
                        "stock_id": sid,
                        "eps_basic": _to_float(r.get("eps_basic")),
                        "eps_diluted": _to_float(r.get("eps_diluted")),
                        "source": "finmind",
                        "year": y,
                        "quarter": q,
                        "updated_at": now_s,
                    }
                )
        except Exception:
            pass
        done += 1
        if done % 50 == 0 and all_rows:
            written += upsert_many(db, _EPS_UPSERT_SQL, all_rows)
            all_rows.clear()
        time.sleep(sleep_sec)
    if all_rows:
        written += upsert_many(db, _EPS_UPSERT_SQL, all_rows)
    return {"source": "finmind", "rows_upserted": written, "stocks_processed": done}


def _parse_openapi_quarter(r: dict[str, Any]) -> tuple[int, int] | None:
    ym = str(_first_non_empty(r, ("資料年月", "YearMonth")) or "").strip()
    if ym.isascii() and ym.isdigit() and len(ym) == 5:
        try:
            roc_y = int(ym[:3])
            mm = int(ym[3:5])
        except ValueError:
            roc_y = 0
            mm = 0
        if roc_y > 0 and 1 <= mm <= 12:
            ad_y = roc_y + 1911
            if 1900 <= ad_y <= 2200:
                return ad_y, (mm - 1) // 3 + 1
    raw_year = str(_first_non_empty(r, ("年度", "Year")) or "").strip()
    raw_q = str(_first_non_empty(r, ("季別", "Season", "Quarter")) or "").strip()
    if (
        raw_year.isascii()
        and raw_year.isdigit()
        and len(raw_year) <= 4
        and raw_q.isascii()
        and raw_q.isdigit()
        and len(raw_q) <= 2
    ):
        try:
            y = int(raw_year)
            q = int(raw_q)
        except ValueError:
            return None
        if y <= 0:
            return None
        ad_y = y + 1911 if y < 1911 else y
        if 1900 <= ad_y <= 2200 and 1 <= q <= 4:
            return ad_y, q
    return None


def load_latest_eps_openapi(db: Session) -> dict[str, Any]:
    """TWSE / TPEx OpenAPI latest quarterly EPS snapshot across all 12 industry templates.

    OpenAPI t187ap06_* publishes cumulative YTD EPS for Q2/Q3/Q4. We convert Q2..Q4 to
    single-quarter EPS strictly by subtracting verified prior quarters Q1..Q(q-1) already
    stored in DB (or in the same batch), and REFUSE writing if any prior quarter is missing.
    """
    ensure_financial_tables(db)
    candidates: dict[tuple[str, int, int], float] = {}
    templates_fetched = 0
    templates_failed = 0
    now_s = datetime.now().isoformat(timespec="seconds")

    for url in OPENAPI_EPS_URLS:
        try:
            resp = requests.get(
                url,
                timeout=45,
                verify=True,
                headers={"User-Agent": "twn-stock-market-analysis/1.0"},
            )
            resp.raise_for_status()
            arr = resp.json()
        except Exception:
            templates_failed += 1
            continue
        if not isinstance(arr, list):
            templates_failed += 1
            continue
        templates_fetched += 1
        for r in arr:
            if not isinstance(r, dict):
                continue
            sid = str(_first_non_empty(r, ("公司代號", "SecuritiesCompanyCode", "Code")) or "").strip()
            if not (sid.isascii() and sid.isdigit() and len(sid) == 4) or sid.startswith("91"):
                continue
            eps_cum = _to_float(
                _first_non_empty(
                    r,
                    ("基本每股盈餘（元）", "基本每股盈餘(元)", "每股盈餘", "EarningsPerShare"),
                )
            )
            if eps_cum is None:
                continue
            parsed_q = _parse_openapi_quarter(r)
            if parsed_q is None:
                continue
            ad_y, q = parsed_q
            candidates[(sid, ad_y, q)] = eps_cum

    needed_years = sorted({ad_y for _, ad_y, q in candidates if q > 1})
    existing_single: dict[tuple[str, int], dict[int, float]] = {}
    protected_quarters: set[tuple[str, int, int]] = set()
    _protected_sources = {"mops", "finmind", "sinotrade"}
    if needed_years:
        year_placeholders = ",".join(f":y{i}" for i in range(len(needed_years)))
        year_params = {f"y{i}": yr for i, yr in enumerate(needed_years)}
        db_rows = db.execute(
            text(
                f"""
                SELECT stock_id, date, year, quarter, eps_basic, LOWER(COALESCE(source, ''))
                FROM quarterly_eps
                WHERE eps_basic IS NOT NULL
                  AND LOWER(COALESCE(source, '')) <> 'pe_implied'
                  AND (year IN ({year_placeholders}) OR year IS NULL)
                """
            ),
            year_params,
        ).fetchall()
        needed_year_set = set(needed_years)
        for row in db_rows:
            if not row or not row[0]:
                continue
            val = _to_float(row[4])
            if val is None:
                continue
            y_val: int | None = None
            q_val: int | None = None
            if row[2] is not None and row[3] is not None:
                try:
                    y_val = int(row[2])
                    q_val = int(row[3])
                except (TypeError, ValueError, OverflowError):
                    y_val = None
                    q_val = None
            if (y_val is None or q_val is None or not (1 <= q_val <= 4)) and row[1]:
                try:
                    d_obj = date.fromisoformat(str(row[1])[:10])
                    y_val = d_obj.year
                    q_val = (d_obj.month - 1) // 3 + 1
                except ValueError:
                    continue
            if y_val is None or q_val is None or y_val not in needed_year_set or not (1 <= q_val <= 4):
                continue
            sid_clean = str(row[0]).strip()
            existing_single.setdefault((sid_clean, y_val), {})[q_val] = val
            if str(row[5] or "").strip().lower() in _protected_sources:
                protected_quarters.add((sid_clean, y_val, q_val))

    rows_to_write: list[dict[str, Any]] = []
    skipped_missing_prior = 0
    for sid, ad_y, q in sorted(candidates.keys()):
        cum_eps = candidates[(sid, ad_y, q)]
        if q == 1:
            single = round(cum_eps, 4)
            if (sid, ad_y, 1) not in protected_quarters:
                existing_single.setdefault((sid, ad_y), {})[1] = single
        else:
            prior_map = existing_single.get((sid, ad_y), {})
            if not all(prev_q in prior_map for prev_q in range(1, q)):
                skipped_missing_prior += 1
                continue
            prior_cum = sum(prior_map[prev_q] for prev_q in range(1, q))
            single_raw = cum_eps - prior_cum
            if not math.isfinite(single_raw):
                skipped_missing_prior += 1
                continue
            single = round(single_raw, 4)
            if (sid, ad_y, q) not in protected_quarters:
                existing_single.setdefault((sid, ad_y), {})[q] = single
        q_end = _quarter_end_date(ad_y, q)
        rows_to_write.append(
            {
                "date": q_end.isoformat(),
                "stock_id": sid,
                "eps_basic": single,
                "eps_diluted": None,
                "source": "twse_openapi",
                "year": ad_y,
                "quarter": q,
                "updated_at": now_s,
            }
        )

    written = upsert_many(db, _EPS_UPSERT_SQL, rows_to_write) if rows_to_write else 0
    return {
        "source": "twse_openapi",
        "rows_upserted": written,
        "templates_fetched": templates_fetched,
        "templates_failed": templates_failed,
        "rows_parsed": len(candidates),
        "skipped_missing_prior": skipped_missing_prior,
    }


def load_real_eps(db: Session, years: int = 5, source: str = "auto") -> dict[str, Any]:
    """
    source: auto | mops | finmind | openapi
    auto = MOPS 優先，失敗或無資料時 FinMind 備援，最後 OpenAPI 快照。
    """
    ensure_financial_tables(db)
    out: dict[str, Any] = {"years": years, "source_requested": source}
    if source in ("auto", "mops"):
        mops_res = load_real_eps_mops(db, years=years)
        out["mops"] = mops_res
        if source == "mops":
            return out
        if int(mops_res.get("rows_upserted") or 0) > 0:
            openapi = load_latest_eps_openapi(db)
            out["openapi"] = openapi
            return out
    if source in ("auto", "finmind"):
        finmind_res = load_real_eps_finmind(db, years=years)
        out["finmind"] = finmind_res
        if source == "finmind":
            return out
    openapi = load_latest_eps_openapi(db)
    out["openapi"] = openapi
    return out
