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


def _pick_eps_from_fs(fs_df: pd.DataFrame) -> pd.DataFrame:
    """
    從財報明細挑出 EPS 欄位：
    - 優先 type 含「基本每股盈餘」
    - 次選 type 含「每股盈餘」
    """
    if fs_df.empty:
        return pd.DataFrame(columns=["date", "stock_id", "eps_basic", "eps_diluted"])

    x = fs_df.copy()
    x["type"] = x["type"].astype(str)
    x["value"] = pd.to_numeric(x["value"], errors="coerce")
    x = x.dropna(subset=["value"])
    x["date"] = pd.to_datetime(x["date"], errors="coerce")
    x = x.dropna(subset=["date"])
    x["stock_id"] = x["stock_id"].astype(str)

    basic = x[x["type"].str.contains("基本每股盈餘", na=False)]
    diluted = x[x["type"].str.contains("稀釋每股盈餘", na=False)]
    if basic.empty:
        basic = x[x["type"].str.contains("每股盈餘", na=False)]

    def _agg(df: pd.DataFrame, col: str) -> pd.DataFrame:
        if df.empty:
            return pd.DataFrame(columns=["date", "stock_id", col])
        g = (
            df.sort_values(["stock_id", "date"])
            .groupby(["date", "stock_id"], as_index=False)["value"]
            .max()
            .rename(columns={"value": col})
        )
        return g

    b = _agg(basic, "eps_basic")
    d = _agg(diluted, "eps_diluted")
    out = pd.merge(b, d, on=["date", "stock_id"], how="outer")
    return out


def _to_float(v: Any) -> float | None:
    try:
        s = str(v).strip().replace(",", "")
        if s in {"", "-", "--", "N/A", "nan"}:
            return None
        return float(s)
    except Exception:
        return None


def _parse_twse_monthly_csv(raw: str, revenue_year: int, revenue_month: int) -> list[dict[str, Any]]:
    """
    解析 MOPS 月營收 CSV（sii/otc 共用）。
    只抽：公司代號 + 當月營收。
    """
    rows: list[dict[str, Any]] = []
    if not raw:
        return rows

    reader = csv.reader(io.StringIO(raw))
    idx_sid = None
    idx_rev = None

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
            continue
        if idx_sid is None or idx_rev is None:
            continue
        if idx_sid >= len(cells) or idx_rev >= len(cells):
            continue
        sid = cells[idx_sid].replace('"', "").replace("'", "").strip()
        if not (sid.isdigit() and len(sid) == 4):
            continue
        rev = _to_float(cells[idx_rev])
        if rev is None:
            continue
        rows.append(
            {
                "date": date(revenue_year, revenue_month, 1).isoformat(),
                "stock_id": sid,
                "revenue": float(rev),
                "revenue_year": int(revenue_year),
                "revenue_month": int(revenue_month),
            }
        )
    return rows


def _fetch_twse_monthly_revenue(roc_year: int, month: int, market: str) -> list[dict[str, Any]]:
    """
    從 MOPS 下載單月營收：
    - market='sii'：上市
    - market='otc'：上櫃
    """
    # MOPS 歷史檔不同時期有不同網域/檔名格式，逐一嘗試
    candidates = [
        f"https://mops.twse.com.tw/nas/t21/{market}/t21sc03_{roc_year}_{month}.csv",
        f"https://mops.twse.com.tw/nas/t21/{market}/t21sc03_{roc_year}_{month:02d}.csv",
        f"https://mopsfin.twse.com.tw/nas/t21/{market}/t21sc03_{roc_year}_{month}.csv",
        f"https://mopsfin.twse.com.tw/nas/t21/{market}/t21sc03_{roc_year}_{month:02d}.csv",
        f"https://mopsov.twse.com.tw/nas/t21/{market}/t21sc03_{roc_year}_{month}.csv",
        f"https://mopsov.twse.com.tw/nas/t21/{market}/t21sc03_{roc_year}_{month:02d}.csv",
    ]
    raw = ""
    for url in candidates:
        try:
            resp = requests.get(
                url,
                timeout=25,
                verify=False,
                headers={"User-Agent": "Mozilla/5.0"},
            )
            if resp.status_code != 200:
                continue
            txt = resp.content.decode("cp950", errors="ignore")
            if "公司代號" in txt and "當月營收" in txt:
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
        f"https://mops.twse.com.tw/nas/t21/{market}/t21sc03_{roc_year}_{month}.csv",
        f"https://mops.twse.com.tw/nas/t21/{market}/t21sc03_{roc_year}_{month:02d}.csv",
        f"https://mopsfin.twse.com.tw/nas/t21/{market}/t21sc03_{roc_year}_{month}.csv",
        f"https://mopsfin.twse.com.tw/nas/t21/{market}/t21sc03_{roc_year}_{month:02d}.csv",
        f"https://mopsov.twse.com.tw/nas/t21/{market}/t21sc03_{roc_year}_{month}.csv",
        f"https://mopsov.twse.com.tw/nas/t21/{market}/t21sc03_{roc_year}_{month:02d}.csv",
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


def _recalc_monthly_revenue_yoy(db: Session) -> int:
    rows = db.execute(
        text(
            """
            SELECT date, stock_id, revenue, revenue_year, revenue_month
            FROM monthly_revenue
            ORDER BY stock_id, date
            """
        )
    ).fetchall()
    if not rows:
        return 0
    rev_lookup: dict[tuple[str, int, int], float] = {}
    parsed_rows: list[tuple[str, str, float, int, int]] = []
    for d_raw, sid_raw, rev_raw, ry_raw, rm_raw in rows:
        rev = _safe_float(rev_raw)
        if rev is None:
            continue
        sid = str(sid_raw)
        d_s = str(d_raw)[:10]
        try:
            d_obj = date.fromisoformat(d_s)
        except ValueError:
            continue
        ry = int(ry_raw) if ry_raw is not None else d_obj.year
        rm = int(rm_raw) if rm_raw is not None else d_obj.month
        rev_lookup[(sid, ry, rm)] = rev
        parsed_rows.append((d_obj.isoformat(), sid, rev, ry, rm))

    now_s = datetime.now().isoformat(timespec="seconds")
    updates: list[dict[str, Any]] = []
    for d_iso, sid, rev, ry, rm in parsed_rows:
        prev_rev = rev_lookup.get((sid, ry - 1, rm))
        if prev_rev is None or prev_rev <= 0:
            continue
        yoy = _safe_float((rev - prev_rev) / prev_rev * 100.0)
        if yoy is None:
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
            arr = requests.get(u, timeout=45, verify=False).json()
        except Exception:
            arr = []
        if not isinstance(arr, list) or not arr:
            continue
        sample = arr[0]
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
            sid = str(r.get(k_sid) or "").strip()
            if sid not in sid_set:
                continue
            ym = str(r.get(k_ym) or "").strip()
            if not (ym.isdigit() and len(ym) == 5):
                continue
            roc_y = int(ym[:3])
            mm = int(ym[3:5])
            if not (1 <= mm <= 12):
                continue
            rev = _to_float(r.get(k_rev))
            if rev is None:
                continue
            ad_y = roc_y + 1911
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


def load_latest_monthly_revenue(db: Session) -> dict[str, Any]:
    """快速同步最新公告月營收，供每日估值刷新使用。"""
    ensure_financial_tables(db)
    sid_set = set(_stock_ids_4digit(db))
    if not sid_set:
        return {"rows_upserted": 0, "stocks": 0, "status": "no_stock_basic"}
    rows = _load_monthly_revenue_from_twse_openapi_latest(db, sid_set)
    latest = db.execute(text("SELECT MAX(date) FROM monthly_revenue")).fetchone()
    return {
        "rows_upserted": rows,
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


def _fetch_twse_per_map(d: date) -> dict[str, float]:
    out: dict[str, float] = {}
    try:
        j = requests.get(
            "https://www.twse.com.tw/exchangeReport/BWIBBU_d",
            params={"response": "json", "date": d.strftime("%Y%m%d"), "selectType": "ALL"},
            timeout=25,
            verify=False,
        ).json()
        if (j.get("stat") or "").startswith("OK"):
            for r in (j.get("data") or []):
                if len(r) < 6:
                    continue
                sid = str(r[0]).strip()
                if not (sid.isdigit() and len(sid) == 4):
                    continue
                pe = _to_float(r[4])
                if pe is not None and pe > 0:
                    out[sid] = pe
    except Exception:
        pass
    return out


def _fetch_tpex_per_map(d: date) -> dict[str, float]:
    out: dict[str, float] = {}
    try:
        roc = f"{d.year - 1911:03d}/{d.month:02d}/{d.day:02d}"
        j = requests.get(
            "https://www.tpex.org.tw/web/stock/aftertrading/peratio_analysis/pera_result.php",
            params={"l": "zh-tw", "o": "json", "d": roc},
            timeout=25,
            verify=False,
        ).json()
        tables = j.get("tables") or []
        if not tables:
            return out
        data = tables[0].get("data") or []
        for line in data:
            s = str(line).strip()
            if not s:
                continue
            parts = s.split()
            if len(parts) < 3:
                continue
            sid = parts[0]
            if not (sid.isdigit() and len(sid) == 4):
                continue
            # 第一個可解析數值視為本益比
            pe = None
            for token in parts[1:]:
                f = _to_float(token)
                if f is not None:
                    pe = f
                    break
            if pe is not None and pe > 0:
                out[sid] = pe
    except Exception:
        pass
    return out


def _load_eps_by_per_quarter(db: Session, start: date, end: date) -> int:
    """
    以公開本益比 + 收盤價推估 EPS（EPS ~= close / PE），按季度基準日寫入 quarterly_eps。
    主要作為財報資料不可用時的穩定 fallback，絕不覆寫真實財報 EPS。
    """
    rows_written = 0
    upsert_sql = """
    INSERT INTO quarterly_eps(date, stock_id, eps_basic, eps_diluted, source, year, quarter, updated_at)
    VALUES(:d, :sid, :b, :di, 'pe_implied', :year, :quarter, :u)
    ON CONFLICT(date, stock_id) DO UPDATE SET
      eps_basic=CASE
        WHEN COALESCE(quarterly_eps.source, 'pe_implied')='pe_implied' THEN excluded.eps_basic
        ELSE quarterly_eps.eps_basic
      END,
      eps_diluted=CASE
        WHEN COALESCE(quarterly_eps.source, 'pe_implied')='pe_implied' THEN excluded.eps_diluted
        ELSE quarterly_eps.eps_diluted
      END,
      source=CASE
        WHEN COALESCE(quarterly_eps.source, 'pe_implied')='pe_implied' THEN 'pe_implied'
        ELSE quarterly_eps.source
      END,
      year=COALESCE(quarterly_eps.year, excluded.year),
      quarter=COALESCE(quarterly_eps.quarter, excluded.quarter),
      updated_at=CASE
        WHEN COALESCE(quarterly_eps.source, 'pe_implied')='pe_implied' THEN excluded.updated_at
        ELSE quarterly_eps.updated_at
      END
    """
    for qd in _quarter_marks(start, end):
        pe_map = {}
        pe_map.update(_fetch_twse_per_map(qd))
        pe_map.update(_fetch_tpex_per_map(qd))
        if not pe_map:
            continue
        now_s = datetime.now().isoformat(timespec="seconds")
        quarter = (qd.month - 1) // 3 + 1
        batch: list[dict[str, Any]] = []
        for sid, pe in pe_map.items():
            if pe <= 0:
                continue
            close = _latest_close_on_or_before(db, sid, qd)
            if close is None or close <= 0:
                continue
            eps = _safe_float(close / pe)
            if eps is None:
                continue
            batch.append(
                {
                    "d": qd.isoformat(),
                    "sid": sid,
                    "b": eps,
                    "di": None,
                    "year": qd.year,
                    "quarter": quarter,
                    "u": now_s,
                }
            )
        if batch:
            rows_written += upsert_many(db, upsert_sql, batch, commit=True)
    return rows_written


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
    eps_source = "twse_tpex_pe_implied_eps"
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

    # EPS：純官方推估（本益比 + 收盤價）
    eps_rows = _load_eps_by_per_quarter(db, start=start, end=end)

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
