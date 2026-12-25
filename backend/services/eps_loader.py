# backend/services/eps_loader.py - 真實季 EPS 載入（MOPS / FinMind / OpenAPI）
from __future__ import annotations

import io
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
_QUARTER_END = {1: (3, 31), 2: (6, 30), 3: (9, 30), 4: (12, 31)}
_EPS_UPSERT_SQL = """
INSERT INTO quarterly_eps(date, stock_id, eps_basic, eps_diluted, source, year, quarter, updated_at)
VALUES(:date, :stock_id, :eps_basic, :eps_diluted, :source, :year, :quarter, :updated_at)
ON CONFLICT(date, stock_id) DO UPDATE SET
  eps_basic=CASE
    WHEN excluded.source='pe_implied' THEN quarterly_eps.eps_basic
    WHEN quarterly_eps.source='pe_implied' THEN excluded.eps_basic
    WHEN excluded.source IN ('mops','finmind','twse_openapi') AND quarterly_eps.source IN ('mops','finmind','twse_openapi')
      THEN excluded.eps_basic
    ELSE excluded.eps_basic
  END,
  eps_diluted=excluded.eps_diluted,
  source=CASE
    WHEN excluded.source='pe_implied' THEN quarterly_eps.source
    WHEN quarterly_eps.source='pe_implied' THEN excluded.source
    ELSE excluded.source
  END,
  year=excluded.year,
  quarter=excluded.quarter,
  updated_at=excluded.updated_at
"""


def _to_float(v: Any) -> float | None:
    try:
        s = str(v).strip().replace(",", "")
        if s in {"", "-", "--", "N/A", "nan", "None"}:
            return None
        return float(s)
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
        sess.get("https://mops.twse.com.tw/mops/web/index", timeout=20, verify=False)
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
        eps_col = None
        for i, c in enumerate(cols):
            if "每股盈餘" in c or "基本每股盈餘" in c:
                eps_col = i
                break
        if eps_col is None:
            continue
        for _, row in tbl.iterrows():
            sid = str(row.iloc[sid_col]).strip()
            sid = re.sub(r"[^0-9]", "", sid)
            if not (sid.isdigit() and len(sid) == 4):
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
            if single is None:
                continue
            out.append(
                {
                    "date": r["date"],
                    "stock_id": str(sid),
                    "eps_basic": round(single, 4),
                    "eps_diluted": None,
                    "source": "mops",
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
        resp = sess.post(_MOPS_EPS_URL, data=data, timeout=45, verify=False)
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
    for ad_year in range(start.year, end.year + 1):
        for q in range(1, 5):
            q_end = _quarter_end_date(ad_year, q)
            if q_end > end:
                continue
            if q_end < start:
                continue
            for market in ("sii", "otc"):
                batch = _fetch_mops_quarter(sess, market, ad_year, q)
                if batch:
                    cumulative_rows.extend(batch)
                    quarters_hit += 1
                time.sleep(0.3)
    single_rows = _cumulative_to_single(cumulative_rows)
    written = upsert_many(db, _EPS_UPSERT_SQL, single_rows) if single_rows else 0
    return {
        "source": "mops",
        "years": years,
        "quarters_hit": quarters_hit,
        "rows_upserted": written,
        "stocks": len({r["stock_id"] for r in single_rows}),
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
    ym = str(r.get("資料年月") or r.get("YearMonth") or "").strip()
    if ym.isdigit() and len(ym) == 5:
        ad_y = int(ym[:3]) + 1911
        mm = int(ym[3:5])
        if 1 <= mm <= 12:
            return ad_y, (mm - 1) // 3 + 1
    raw_year = str(r.get("年度") or r.get("Year") or "").strip()
    raw_q = str(r.get("季別") or r.get("Quarter") or "").strip()
    if raw_year.isdigit() and raw_q.isdigit():
        y = int(raw_year)
        if y < 1911:
            y += 1911
        q = int(raw_q)
        if 1 <= q <= 4:
            return y, q
    return None


def load_latest_eps_openapi(db: Session) -> dict[str, Any]:
    """TWSE / TPEx OpenAPI latest quarterly EPS snapshot."""
    ensure_financial_tables(db)
    urls = [
        "https://openapi.twse.com.tw/v1/opendata/t187ap06_L_ci",
        "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap06_O_ci",
    ]
    rows: list[dict[str, Any]] = []
    now_s = datetime.now().isoformat(timespec="seconds")
    for url in urls:
        try:
            resp = requests.get(url, timeout=45, verify=False)
            resp.raise_for_status()
            arr = resp.json()
        except Exception:
            continue
        if not isinstance(arr, list):
            continue
        for r in arr:
            if not isinstance(r, dict):
                continue
            sid = str(r.get("公司代號") or r.get("Code") or "").strip()
            if not (sid.isdigit() and len(sid) == 4):
                continue
            eps = _to_float(
                r.get("基本每股盈餘（元）")
                or r.get("基本每股盈餘(元)")
                or r.get("每股盈餘")
                or r.get("EarningsPerShare")
            )
            if eps is None:
                continue
            parsed_q = _parse_openapi_quarter(r)
            if parsed_q is None:
                continue
            ad_y, q = parsed_q
            q_end = _quarter_end_date(ad_y, q)
            rows.append(
                {
                    "date": q_end.isoformat(),
                    "stock_id": sid,
                    "eps_basic": eps,
                    "eps_diluted": None,
                    "source": "twse_openapi",
                    "year": ad_y,
                    "quarter": q,
                    "updated_at": now_s,
                }
            )
    written = upsert_many(db, _EPS_UPSERT_SQL, rows) if rows else 0
    return {"source": "twse_openapi", "rows_upserted": written}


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
