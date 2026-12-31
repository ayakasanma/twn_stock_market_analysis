from __future__ import annotations

from datetime import date, datetime, timedelta
import csv
import io
import math
from typing import Any

import pandas as pd
import requests
from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.services.bulk_write import upsert_many
from backend.services.sql_compat import FOUR_DIGIT_STOCK_SQL


def _chunks(arr: list[str], n: int) -> list[list[str]]:
    return [arr[i : i + n] for i in range(0, len(arr), n)]


def _safe_float(v: Any) -> float | None:
    if v is None:
        return None
    try:
        f = float(v)
        if not math.isfinite(f):
            return None
        return f
    except Exception:
        return None


def _month_start(d: date) -> date:
    return date(d.year, d.month, 1)


def _add_months(d: date, months: int) -> date:
    y = d.year + (d.month - 1 + months) // 12
    m = (d.month - 1 + months) % 12 + 1
    return date(y, m, 1)


def _iter_months(start_month: date, end_month: date) -> list[date]:
    out: list[date] = []
    cur = _month_start(start_month)
    end_m = _month_start(end_month)
    while cur <= end_m:
        out.append(cur)
        cur = _add_months(cur, 1)
    return out


def ensure_financial_tables(db: Session) -> None:
    db.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS monthly_revenue (
              date TEXT NOT NULL,
              stock_id TEXT NOT NULL,
              revenue REAL,
              revenue_year INTEGER,
              revenue_month INTEGER,
              yoy_pct REAL,
              updated_at TEXT,
              PRIMARY KEY (date, stock_id)
            )
            """
        )
    )
    db.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS quarterly_eps (
              date TEXT NOT NULL,
              stock_id TEXT NOT NULL,
              eps_basic REAL,
              eps_diluted REAL,
              source TEXT,
              year INTEGER,
              quarter INTEGER,
              updated_at TEXT,
              PRIMARY KEY (date, stock_id)
            )
            """
        )
    )
    db.commit()


def _stock_ids_4digit(db: Session) -> list[str]:
    rows = db.execute(
        text(
            f"""
            SELECT stock_id
            FROM stock_basic
            WHERE {FOUR_DIGIT_STOCK_SQL}
            ORDER BY stock_id
            """
        )
    ).fetchall()
    return [str(r[0]) for r in rows if r and r[0]]


_BASIC_EPS_EXACT = frozenset(
    {"基本每股盈餘", "基本每股盈餘(元)", "基本每股盈餘（元）", "基本每股盈餘合計"}
)
_DILUTED_EPS_EXACT = frozenset(
    {"稀釋每股盈餘", "稀釋每股盈餘(元)", "稀釋每股盈餘（元）", "稀釋每股盈餘合計"}
)
_BASIC_EPS_DISQUALIFIERS = ("停業", "稀釋", "稅前")
_DILUTED_EPS_DISQUALIFIERS = ("停業", "稅前")


def _eps_basic_priority(label: str) -> int | None:
    s = str(label or "").strip()
    if not s:
        return None
    if any(bad in s for bad in _BASIC_EPS_DISQUALIFIERS):
        return None
    if s in _BASIC_EPS_EXACT:
        return 0
    if "基本每股盈餘" in s:
        if "繼續營業" not in s:
            return 1
        return 2
    if "每股盈餘" in s:
        return 3
    if s.upper() == "EPS":
        return 4
    return None


def _eps_diluted_priority(label: str) -> int | None:
    s = str(label or "").strip()
    if not s:
        return None
    if any(bad in s for bad in _DILUTED_EPS_DISQUALIFIERS):
        return None
    if s in _DILUTED_EPS_EXACT:
        return 0
    if "稀釋每股盈餘" in s:
        if "繼續營業" not in s:
            return 1
        return 2
    return None


def _pick_eps_from_fs(fs_df: pd.DataFrame) -> pd.DataFrame:
    """
    從財報明細決定性挑出 EPS 欄位（以優先序挑選，不使用 .max() 避免混入較大的繼續營業或稅前數值）：
    - eps_basic: 精確「基本每股盈餘」 > 非繼續營業/非稅前「基本每股盈餘」 > 繼續營業基本每股盈餘 > 一般每股盈餘 > 泛用 type="EPS"
    - eps_diluted: 精確「稀釋每股盈餘」 > 非繼續營業/非稅前「稀釋每股盈餘」 > 繼續營業稀釋每股盈餘
    """
    if fs_df.empty:
        return pd.DataFrame(columns=["date", "stock_id", "eps_basic", "eps_diluted"])

    x = fs_df.copy()
    x["type"] = x["type"].fillna("").astype(str)
    has_origin = "origin_name" in x.columns
    if has_origin:
        x["origin_name"] = x["origin_name"].fillna("").astype(str)
    x["value"] = pd.to_numeric(x["value"], errors="coerce")
    x = x[x["value"].apply(lambda v: v is not None and math.isfinite(float(v)))]
    x["date"] = pd.to_datetime(x["date"], errors="coerce")
    x = x.dropna(subset=["date"])
    if x.empty:
        return pd.DataFrame(columns=["date", "stock_id", "eps_basic", "eps_diluted"])
    x["stock_id"] = x["stock_id"].astype(str)

    def _row_priority(row: Any, fn: Any, disqualifiers: tuple[str, ...]) -> int | None:
        t_str = str(row["type"] or "").strip()
        o_str = str(row["origin_name"] or "").strip() if has_origin else ""
        if any(bad in t_str for bad in disqualifiers) or any(bad in o_str for bad in disqualifiers):
            return None
        p_type = fn(t_str)
        p_origin = fn(o_str) if o_str else None
        if o_str:
            if p_origin is not None:
                if t_str.upper() == "EPS" or p_type is None:
                    return p_origin
                return min(p_type, p_origin)
            if t_str.upper() == "EPS" and ("每股盈餘" in o_str or "eps" in o_str.lower()):
                return None
        return p_type

    def _select_by_priority(
        df: pd.DataFrame,
        col: str,
        fn: Any,
        disqualifiers: tuple[str, ...],
    ) -> pd.DataFrame:
        priorities = [_row_priority(r, fn, disqualifiers) for _, r in df.iterrows()]
        sub = df.copy()
        sub["_priority"] = priorities
        sub = sub.dropna(subset=["_priority"])
        if sub.empty:
            return pd.DataFrame(columns=["date", "stock_id", col])
        sub["_priority"] = sub["_priority"].astype(int)
        selected = (
            sub.sort_values(["stock_id", "date", "_priority"], kind="mergesort")
            .drop_duplicates(subset=["date", "stock_id"], keep="first")[["date", "stock_id", "value"]]
            .rename(columns={"value": col})
        )
        return selected

    b = _select_by_priority(x, "eps_basic", _eps_basic_priority, _BASIC_EPS_DISQUALIFIERS)
    d = _select_by_priority(x, "eps_diluted", _eps_diluted_priority, _DILUTED_EPS_DISQUALIFIERS)
    out = pd.merge(b, d, on=["date", "stock_id"], how="outer")
    return out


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


def _decode_mops_csv_bytes(content: Any) -> str:
    """Decode MOPS CSV payloads (UTF-8-SIG on modern mopsov mirrors, CP950 on legacy archives)."""
    if not isinstance(content, (bytes, bytearray)):
        return ""
    for enc, errors in (("utf-8-sig", "strict"), ("cp950", "ignore"), ("utf-8", "ignore")):
        try:
            txt = content.decode(enc, errors=errors)
        except UnicodeDecodeError:
            continue
        if "公司代號" in txt and "當月營收" in txt:
            return txt
    return ""


def _parse_twse_monthly_csv(raw: str, revenue_year: int, revenue_month: int) -> list[dict[str, Any]]:
    """
    解析 MOPS 月營收 CSV（sii/otc 共用）。
    抽取：公司代號 + 當月營收 +（若有）去年同月增減(%)。
    """
    rows: list[dict[str, Any]] = []
    if not raw:
        return rows

    reader = csv.reader(io.StringIO(raw))
    idx_sid = None
    idx_rev = None
    idx_yoy = None

    for line in reader:
        if not line:
            continue
        cells = [str(c or "").strip() for c in line]
        if not any(cells):
            continue
        head = "".join(cells)
        if "公司代號" in head and "當月營收" in head:
            idx_sid = next((i for i, c in enumerate(cells) if "公司代號" in c), None)
            idx_rev = next((i for i, c in enumerate(cells) if "當月營收" in c), None)
            idx_yoy = next((i for i, c in enumerate(cells) if "去年同月增減" in c), None)
            continue
        if idx_sid is None or idx_rev is None:
            continue
        if idx_sid >= len(cells) or idx_rev >= len(cells):
            continue
        sid = cells[idx_sid].replace('"', "").replace("'", "").strip()
        if not (sid.isascii() and sid.isdigit() and len(sid) == 4):
            continue
        rev = _to_float(cells[idx_rev])
        if rev is None:
            continue
        yoy_val = (
            _to_float(cells[idx_yoy])
            if (idx_yoy is not None and idx_yoy < len(cells))
            else None
        )
        rows.append(
            {
                "date": date(revenue_year, revenue_month, 1).isoformat(),
                "stock_id": sid,
                "revenue": float(rev),
                "revenue_year": int(revenue_year),
                "revenue_month": int(revenue_month),
                "yoy_pct": yoy_val,
            }
        )
    return rows


def _fetch_twse_monthly_revenue(roc_year: int, month: int, market: str) -> list[dict[str, Any]]:
    """
    從 MOPS 下載單月營收：
    - market='sii'：上市
    - market='otc'：上櫃
    """
    # MOPS 歷史檔目前以 mopsov.twse.com.tw 最穩定且回傳 UTF-8-SIG，優先嘗試再 fallback 舊網域
    candidates = [
        f"https://mopsov.twse.com.tw/nas/t21/{market}/t21sc03_{roc_year}_{month}.csv",
        f"https://mopsov.twse.com.tw/nas/t21/{market}/t21sc03_{roc_year}_{month:02d}.csv",
        f"https://mops.twse.com.tw/nas/t21/{market}/t21sc03_{roc_year}_{month}.csv",
        f"https://mops.twse.com.tw/nas/t21/{market}/t21sc03_{roc_year}_{month:02d}.csv",
        f"https://mopsfin.twse.com.tw/nas/t21/{market}/t21sc03_{roc_year}_{month}.csv",
        f"https://mopsfin.twse.com.tw/nas/t21/{market}/t21sc03_{roc_year}_{month:02d}.csv",
    ]
    raw = ""
    for url in candidates:
        try:
            resp = requests.get(
                url,
                timeout=20,
                verify=True,
                headers={"User-Agent": "Mozilla/5.0"},
            )
            if resp.status_code != 200:
                continue
            txt = _decode_mops_csv_bytes(resp.content)
            if txt:
                raw = txt
                break
        except Exception:
            continue
    if not raw:
        return []
    ad_year = roc_year + 1911
    return _parse_twse_monthly_csv(raw, ad_year, month)


def _try_import_playwright():
    try:
        from playwright.sync_api import sync_playwright  # type: ignore
        return sync_playwright
    except Exception:
        return None


def _fetch_mops_monthly_revenue_via_browser(
    roc_year: int,
    month: int,
    market: str,
    page: Any,
) -> list[dict[str, Any]]:
    """
    用真實瀏覽器 session 嘗試抓 MOPS 歷史月報 CSV 內容。
    """
    candidates = [
        f"https://mopsov.twse.com.tw/nas/t21/{market}/t21sc03_{roc_year}_{month}.csv",
        f"https://mopsov.twse.com.tw/nas/t21/{market}/t21sc03_{roc_year}_{month:02d}.csv",
        f"https://mops.twse.com.tw/nas/t21/{market}/t21sc03_{roc_year}_{month}.csv",
        f"https://mops.twse.com.tw/nas/t21/{market}/t21sc03_{roc_year}_{month:02d}.csv",
        f"https://mopsfin.twse.com.tw/nas/t21/{market}/t21sc03_{roc_year}_{month}.csv",
        f"https://mopsfin.twse.com.tw/nas/t21/{market}/t21sc03_{roc_year}_{month:02d}.csv",
    ]
    raw = ""
    for u in candidates:
        try:
            page.goto(u, wait_until="domcontentloaded", timeout=25000)
            txt = page.content()
            # 可能是 HTML 包裹，取純文字備援
            body_txt = page.inner_text("body") if page.locator("body").count() else ""
            merged = (txt or "") + "\n" + (body_txt or "")
            if "公司代號" in merged and "當月營收" in merged:
                raw = merged
                break
        except Exception:
            continue
    if not raw:
        return []
    ad_year = roc_year + 1911
    return _parse_twse_monthly_csv(raw, ad_year, month)


def _upsert_monthly_revenue_rows(db: Session, rows: list[dict[str, Any]]) -> int:
    if not rows:
        return 0
    now_s = datetime.now().isoformat(timespec="seconds")
    payload = [
        {
            "d": r["date"],
            "sid": r["stock_id"],
            "rev": r["revenue"],
            "y": r["revenue_year"],
            "m": r["revenue_month"],
            "yoy": _safe_float(r.get("yoy_pct")),
            "u": now_s,
        }
        for r in rows
    ]
    sql = """
    INSERT INTO monthly_revenue(date, stock_id, revenue, revenue_year, revenue_month, yoy_pct, updated_at)
    VALUES(:d, :sid, :rev, :y, :m, :yoy, :u)
    ON CONFLICT(date, stock_id) DO UPDATE SET
      revenue=excluded.revenue,
      revenue_year=excluded.revenue_year,
      revenue_month=excluded.revenue_month,
      yoy_pct=COALESCE(excluded.yoy_pct, monthly_revenue.yoy_pct),
      updated_at=excluded.updated_at
    """
    return upsert_many(db, sql, payload, commit=True)


def _parse_valid_int_in_range(raw: Any, lo: int, hi: int) -> int | None:
    if raw is None or isinstance(raw, bool) or (
        type(raw).__module__ == "numpy" and type(raw).__name__ in ("bool", "bool_")
    ):
        return None
    if isinstance(raw, int):
        val = int(raw)
    elif isinstance(raw, float):
        if not math.isfinite(raw) or not raw.is_integer():
            return None
        val = int(raw)
    elif isinstance(raw, str):
        s = raw.strip()
        if not s or not (s.isascii() and s.isdigit() and len(s) <= 4):
            return None
        try:
            val = int(s)
        except ValueError:
            return None
    else:
        try:
            fv = float(raw)
            if not math.isfinite(fv) or not fv.is_integer():
                return None
            val = int(fv)
        except (TypeError, ValueError, OverflowError):
            return None
    return val if lo <= val <= hi else None


def _recalc_monthly_revenue_yoy(db: Session) -> int:
    rows = db.execute(
        text(
            """
            SELECT date, stock_id, revenue, revenue_year, revenue_month, yoy_pct
            FROM monthly_revenue
            ORDER BY stock_id, date
            """
        )
    ).fetchall()
    if not rows:
        return 0
    rev_lookup: dict[tuple[str, int, int], float] = {}
    parsed_rows: list[tuple[str, str, float, int, int, float | None]] = []
    for d_raw, sid_raw, rev_raw, ry_raw, rm_raw, existing_yoy_raw in rows:
        rev = _safe_float(rev_raw)
        if rev is None:
            continue
        sid = str(sid_raw)
        d_s = str(d_raw)[:10]
        try:
            d_obj = date.fromisoformat(d_s)
        except ValueError:
            continue
        ry_cand = _parse_valid_int_in_range(ry_raw, 1900, 2200)
        rm_cand = _parse_valid_int_in_range(rm_raw, 1, 12)
        if ry_cand is not None and rm_cand is not None:
            ry, rm = ry_cand, rm_cand
        else:
            ry, rm = d_obj.year, d_obj.month
        rev_lookup[(sid, ry, rm)] = rev
        parsed_rows.append((str(d_raw), sid, rev, ry, rm, _safe_float(existing_yoy_raw)))

    now_s = datetime.now().isoformat(timespec="seconds")
    updates: list[dict[str, Any]] = []
    for d_iso, sid, rev, ry, rm, existing_yoy in parsed_rows:
        prev_rev = rev_lookup.get((sid, ry - 1, rm))
        if prev_rev is None or prev_rev <= 0:
            continue
        yoy = _safe_float((rev - prev_rev) / prev_rev * 100.0)
        if yoy is None:
            continue
        if existing_yoy is not None and abs(existing_yoy - yoy) < 1e-6:
            continue
        updates.append({"yoy": yoy, "u": now_s, "d": d_iso, "sid": sid})

    if not updates:
        return 0
    update_sql = """
    UPDATE monthly_revenue
    SET yoy_pct=COALESCE(:yoy, yoy_pct), updated_at=:u
    WHERE date=:d AND stock_id=:sid
    """
    return upsert_many(db, update_sql, updates, commit=True)


def _load_monthly_revenue_from_twse_openapi_latest(db: Session, sid_set: set[str]) -> int:
    """
    免費 OpenAPI 月營收最新快照。資料源本身已有 YoY，優先保存，
    讓沒有完整 12 個月歷史的新資料庫也能立刻用於前瞻估值。
    """
    urls = [
        "https://openapi.twse.com.tw/v1/opendata/t187ap05_L",
        "https://openapi.twse.com.tw/v1/opendata/t187ap05_P",
        "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap05_O",
    ]
    rows: list[dict[str, Any]] = []
    for u in urls:
        try:
            resp = requests.get(
                u,
                timeout=45,
                verify=True,
                headers={"User-Agent": "twn-stock-market-analysis/1.0"},
            )
            resp.raise_for_status()
            arr = resp.json()
        except Exception:
            arr = []
        if not isinstance(arr, list) or not arr:
            continue
        sample = arr[0]
        if not isinstance(sample, dict):
            continue
        k_sid = next((k for k in ("公司代號", "SecuritiesCompanyCode", "Code") if k in sample), None)
        k_ym = next((k for k in ("資料年月", "YearMonth") if k in sample), None)
        k_rev = next((k for k in ("營業收入-當月營收", "MonthlyRevenue", "Revenue") if k in sample), None)
        k_yoy = next(
            (k for k in ("營業收入-去年同月增減(%)", "MonthlyRevenueYoY", "YoY") if k in sample),
            None,
        )
        if not (k_sid and k_ym and k_rev):
            continue
        for r in arr:
            if not isinstance(r, dict):
                continue
            sid = str(r.get(k_sid) or "").strip()
            if sid not in sid_set:
                continue
            ym = str(r.get(k_ym) or "").strip()
            if not (ym.isascii() and ym.isdigit() and len(ym) == 5):
                continue
            try:
                roc_y = int(ym[:3])
                mm = int(ym[3:5])
            except ValueError:
                continue
            if roc_y <= 0 or not (1 <= mm <= 12):
                continue
            rev = _to_float(r.get(k_rev))
            if rev is None:
                continue
            ad_y = roc_y + 1911
            if not (1900 <= ad_y <= 2200):
                continue
            rows.append(
                {
                    "date": date(ad_y, mm, 1).isoformat(),
                    "stock_id": sid,
                    "revenue": float(rev),
                    "revenue_year": ad_y,
                    "revenue_month": mm,
                    "yoy_pct": _to_float(r.get(k_yoy)) if k_yoy else None,
                }
            )
    if not rows:
        return 0
    dedup: dict[tuple[str, str], dict[str, Any]] = {}
    for r in rows:
        dedup[(r["date"], r["stock_id"])] = r
    return _upsert_monthly_revenue_rows(db, list(dedup.values()))


def _backfill_missing_recent_monthly_revenue(
    db: Session,
    sid_set: set[str],
    *,
    target_months: int = 12,
    as_of: date | None = None,
) -> dict[str, int]:
    """Fail-soft backfill of missing months in the trailing 12-month revenue window via MOPS CSVs.

    Ensures the valuation engine has a contiguous 12-month TTM revenue history for `current_ps`
    and `peer_ps` without re-fetching months that are already populated in SQLite.
    """
    if not sid_set or target_months <= 0:
        return {"rows_upserted": 0, "months_filled": 0}
    today = as_of or date.today()
    latest_row = db.execute(text("SELECT MAX(date) FROM monthly_revenue")).fetchone()
    anchor_month: date | None = None
    if latest_row and latest_row[0]:
        try:
            anchor_month = _month_start(date.fromisoformat(str(latest_row[0])[:10]))
        except ValueError:
            anchor_month = None
    if anchor_month is None:
        anchor_month = _add_months(_month_start(today), -1 if today.day >= 11 else -2)

    coverage_rows = db.execute(
        text(
            """
            SELECT revenue_year, revenue_month, COUNT(DISTINCT stock_id)
            FROM monthly_revenue
            WHERE revenue_year IS NOT NULL AND revenue_month IS NOT NULL
            GROUP BY revenue_year, revenue_month
            """
        )
    ).fetchall()
    covered_counts: dict[tuple[int, int], int] = {}
    for ry_raw, rm_raw, cnt_raw in coverage_rows:
        ry = _parse_valid_int_in_range(ry_raw, 1900, 2200)
        rm = _parse_valid_int_in_range(rm_raw, 1, 12)
        if ry is not None and rm is not None:
            covered_counts[(ry, rm)] = int(cnt_raw or 0)

    min_stocks_for_covered = min(500, max(1, int(len(sid_set) * 0.5)))
    missing_months: list[date] = []
    for offset in range(int(target_months)):
        m_dt = _add_months(anchor_month, -offset)
        if covered_counts.get((m_dt.year, m_dt.month), 0) < min_stocks_for_covered:
            missing_months.append(m_dt)

    if not missing_months:
        return {"rows_upserted": 0, "months_filled": 0}

    rows_written = 0
    months_filled = 0
    consecutive_empty = 0
    for m_dt in missing_months:
        roc_y = m_dt.year - 1911
        if roc_y <= 0:
            continue
        month_rows: list[dict[str, Any]] = []
        month_rows.extend(_fetch_twse_monthly_revenue(roc_y, m_dt.month, "sii"))
        month_rows.extend(_fetch_twse_monthly_revenue(roc_y, m_dt.month, "otc"))
        filtered = [r for r in month_rows if r.get("stock_id") in sid_set]
        if not filtered:
            consecutive_empty += 1
            if consecutive_empty >= 2:
                break
            continue
        consecutive_empty = 0
        dedup: dict[tuple[str, str], dict[str, Any]] = {}
        for r in filtered:
            dedup[(r["date"], r["stock_id"])] = r
        rows_written += _upsert_monthly_revenue_rows(db, list(dedup.values()))
        months_filled += 1
    return {"rows_upserted": rows_written, "months_filled": months_filled}


def load_latest_monthly_revenue(db: Session, *, backfill_months: int = 12) -> dict[str, Any]:
    """快速同步最新公告月營收、補齊近 12 個月缺口並立即重算缺失 YoY，供每日估值刷新使用。"""
    ensure_financial_tables(db)
    sid_set = set(_stock_ids_4digit(db))
    if not sid_set:
        return {"rows_upserted": 0, "yoy_updated": 0, "stocks": 0, "status": "no_stock_basic"}
    rows = _load_monthly_revenue_from_twse_openapi_latest(db, sid_set)
    backfill = _backfill_missing_recent_monthly_revenue(
        db,
        sid_set,
        target_months=max(0, int(backfill_months)),
    )
    rows += int(backfill.get("rows_upserted") or 0)
    yoy_updated = _recalc_monthly_revenue_yoy(db)
    latest = db.execute(text("SELECT MAX(date) FROM monthly_revenue")).fetchone()
    return {
        "rows_upserted": rows,
        "backfill_months_filled": int(backfill.get("months_filled") or 0),
        "yoy_updated": yoy_updated,
        "stocks": len(sid_set),
        "latest_date": str(latest[0]) if latest and latest[0] else None,
    }


def _load_monthly_revenue_mops_history_browser(
    db: Session,
    sid_set: set[str],
    month_start: date,
    month_end: date,
) -> dict[str, Any]:
    sync_playwright = _try_import_playwright()
    if sync_playwright is None:
        return {"rows": 0, "months_hit": 0, "enabled": False}

    rows = 0
    months_hit = 0
    with sync_playwright() as p:
        browser = None
        # 優先使用系統 Edge（真實瀏覽器 session），失敗再用 bundled chromium
        try:
            browser = p.chromium.launch(channel="msedge", headless=True)
        except Exception:
            try:
                browser = p.chromium.launch(headless=True)
            except Exception:
                browser = None
        if browser is None:
            return {"rows": 0, "months_hit": 0, "enabled": False}
        context = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            )
        )
        page = context.new_page()
        # 先開首頁建立 session
        try:
            page.goto("https://mops.twse.com.tw/mops/web/index", wait_until="domcontentloaded", timeout=25000)
        except Exception:
            pass

        for m in _iter_months(month_start, month_end):
            roc_y = m.year - 1911
            month_rows: list[dict[str, Any]] = []
            month_rows.extend(_fetch_mops_monthly_revenue_via_browser(roc_y, m.month, "sii", page))
            month_rows.extend(_fetch_mops_monthly_revenue_via_browser(roc_y, m.month, "otc", page))
            if not month_rows:
                continue
            month_rows = [r for r in month_rows if r["stock_id"] in sid_set]
            if not month_rows:
                continue
            months_hit += 1
            rows += _upsert_monthly_revenue_rows(db, month_rows)

        context.close()
        browser.close()
    return {"rows": rows, "months_hit": months_hit, "enabled": True}


def _quarter_marks(start: date, end: date) -> list[date]:
    marks: list[date] = []
    y = start.year
    while y <= end.year:
        for m, d in [(3, 31), (6, 30), (9, 30), (12, 31)]:
            qd = date(y, m, d)
            if start <= qd <= end:
                marks.append(qd)
        y += 1
    return marks


def _latest_close_on_or_before(db: Session, stock_id: str, d: date) -> float | None:
    row = db.execute(
        text(
            """
            SELECT close
            FROM kline_technical
            WHERE stock_id=:sid AND date<=:d
              AND close IS NOT NULL AND close > 0
              AND (volume IS NULL OR volume > 0)
            ORDER BY date DESC
            LIMIT 1
            """
        ),
        {"sid": stock_id, "d": d.isoformat()},
    ).fetchone()
    return float(row[0]) if row and row[0] is not None else None


def _candidate_trading_dates(d: date, max_lookback_days: int = 7) -> list[date]:
    """Return weekday candidate dates starting from d and looking back up to max_lookback_days."""
    out: list[date] = []
    for offset in range(0, max(0, int(max_lookback_days)) + 1):
        cand = d - timedelta(days=offset)
        if cand.weekday() < 5:
            out.append(cand)
    return out


def _fetch_twse_per_map(d: date) -> dict[str, float]:
    for cand in _candidate_trading_dates(d):
        out: dict[str, float] = {}
        try:
            resp = requests.get(
                "https://www.twse.com.tw/exchangeReport/BWIBBU_d",
                params={"response": "json", "date": cand.strftime("%Y%m%d"), "selectType": "ALL"},
                timeout=25,
                verify=True,
                headers={"User-Agent": "twn-stock-market-analysis/1.0"},
            )
            resp.raise_for_status()
            j = resp.json()
            if not isinstance(j, dict) or not (j.get("stat") or "").startswith("OK"):
                continue
            fields = [str(f).strip() for f in (j.get("fields") or [])]
            sid_idx = next((i for i, f in enumerate(fields) if "代號" in f), 0)
            pe_idx = next(
                (i for i, f in enumerate(fields) if "本益比" in f),
                5 if len(fields) >= 8 else 4,
            )
            req_len = max(sid_idx, pe_idx) + 1
            for r in (j.get("data") or []):
                if not isinstance(r, (list, tuple)) or len(r) < req_len:
                    continue
                sid = str(r[sid_idx]).strip()
                if not (sid.isascii() and sid.isdigit() and len(sid) == 4):
                    continue
                pe = _to_float(r[pe_idx])
                if pe is not None and math.isfinite(pe) and pe > 0:
                    out[sid] = pe
        except Exception:
            continue
        if out:
            return out
    return {}


def _fetch_tpex_per_map(d: date) -> dict[str, float]:
    for cand in _candidate_trading_dates(d):
        out: dict[str, float] = {}
        try:
            roc = f"{cand.year - 1911:03d}/{cand.month:02d}/{cand.day:02d}"
            resp = requests.get(
                "https://www.tpex.org.tw/web/stock/aftertrading/peratio_analysis/pera_result.php",
                params={"l": "zh-tw", "o": "json", "d": roc},
                timeout=25,
                verify=True,
                headers={"User-Agent": "twn-stock-market-analysis/1.0"},
            )
            resp.raise_for_status()
            j = resp.json()
            if not isinstance(j, dict):
                continue
            tables = j.get("tables") or []
            if not tables or not isinstance(tables[0], dict):
                continue
            fields = [str(f).strip() for f in (tables[0].get("fields") or [])]
            sid_idx = next((i for i, f in enumerate(fields) if "代號" in f), 0)
            pe_idx = next((i for i, f in enumerate(fields) if "本益比" in f), 2)
            req_len = max(sid_idx, pe_idx) + 1
            data = tables[0].get("data") or []
            for row in data:
                if isinstance(row, (list, tuple)):
                    if len(row) < req_len:
                        continue
                    sid = str(row[sid_idx]).strip()
                    if not (sid.isascii() and sid.isdigit() and len(sid) == 4):
                        continue
                    pe = _to_float(row[pe_idx])
                elif isinstance(row, str):
                    parts = row.strip().split()
                    if len(parts) < req_len:
                        continue
                    sid = parts[sid_idx].strip()
                    if not (sid.isascii() and sid.isdigit() and len(sid) == 4):
                        continue
                    pe = _to_float(parts[pe_idx])
                else:
                    continue
                if pe is not None and math.isfinite(pe) and pe > 0:
                    out[sid] = pe
        except Exception:
            continue
        if out:
            return out
    return {}


def _load_eps_by_per_quarter(db: Session, start: date, end: date) -> int:
    """Deprecated safe no-op: NEVER insert 4Q TTM annual close/PE into single-quarter quarterly_eps.

    ``close / PE`` represents 4-quarter trailing annual EPS, not a single quarter. Writing it into
    single-quarter ``quarterly_eps`` corrupts 4-quarter TTM sums by ~4x (0.25x P/E). Real quarterly
    EPS must come from MOPS / FinMind / Sinotrade single-quarter loaders.
    """
    _ = (db, start, end)
    return 0


def load_financial_two_years(
    db: Session,
    years: int = 2,
    batch_size: int = 120,
) -> dict[str, Any]:
    """
    下載近 N 年（月營收 + EPS），寫入：
    - monthly_revenue
    - quarterly_eps
    """
    from backend.services.scheduled_refresh import taipei_today

    ensure_financial_tables(db)

    end = taipei_today()
    start = end - timedelta(days=365 * max(1, years) + 45)
    start_s = start.strftime("%Y-%m-%d")
    end_s = end.strftime("%Y-%m-%d")

    sids = _stock_ids_4digit(db)
    if not sids:
        return {
            "start": start_s,
            "end": end_s,
            "stock_count": 0,
            "monthly_rows_upserted": 0,
            "eps_rows_upserted": 0,
            "note": "stock_basic 無資料，請先載入股票清單",
        }

    monthly_rows = 0
    eps_rows = 0
    eps_source = "pe_implied_disabled"
    monthly_source = "twse_openapi+mops_history"
    history_month_hits = 0
    browser_history_used = False

    sid_set = set(sids)
    # 先吃官方 OpenAPI（最新月份）
    monthly_rows += _load_monthly_revenue_from_twse_openapi_latest(db, sid_set)

    # 逐月回補官方 MOPS 歷史月報（真實瀏覽器 session）
    month_end = _month_start(end)
    month_start = _add_months(month_end, -(years * 12 + 12))
    hist = _load_monthly_revenue_mops_history_browser(
        db=db,
        sid_set=sid_set,
        month_start=month_start,
        month_end=month_end,
    )
    monthly_rows += int(hist.get("rows") or 0)
    history_month_hits = int(hist.get("months_hit") or 0)
    browser_history_used = bool(hist.get("enabled"))

    # 若瀏覽器流程失敗，仍保留原官方 HTTP 掃描嘗試
    if history_month_hits == 0:
        for m in _iter_months(month_start, month_end):
            roc_y = m.year - 1911
            month_rows: list[dict[str, Any]] = []
            month_rows.extend(_fetch_twse_monthly_revenue(roc_y, m.month, "sii"))
            month_rows.extend(_fetch_twse_monthly_revenue(roc_y, m.month, "otc"))
            if not month_rows:
                continue
            month_rows = [r for r in month_rows if r["stock_id"] in sid_set]
            if not month_rows:
                continue
            history_month_hits += 1
            monthly_rows += _upsert_monthly_revenue_rows(db, month_rows)

    _recalc_monthly_revenue_yoy(db)
    month_cov = db.execute(
        text(
            """
            SELECT COUNT(*) AS n
            FROM (
              SELECT DISTINCT substr(date,1,7) AS ym
              FROM monthly_revenue
            ) t
            """
        )
    ).fetchone()
    covered_months = int(month_cov[0]) if month_cov and month_cov[0] is not None else 0

    # Never synthesize 4Q TTM close/PE into single-quarter quarterly_eps.
    eps_rows = 0
    eps_source = "pe_implied_disabled"

    return {
        "start": start_s,
        "end": end_s,
        "stock_count": len(sids),
        "monthly_rows_upserted": monthly_rows,
        "monthly_source": monthly_source,
        "monthly_history_months_hit": history_month_hits,
        "monthly_history_browser_enabled": browser_history_used,
        "monthly_covered_months": covered_months,
        "eps_rows_upserted": eps_rows,
        "eps_source": eps_source,
    }
