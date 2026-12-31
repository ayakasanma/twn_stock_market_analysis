# backend/services/sinotrade_market_loader.py
# 免費資料管線：TWSE/TPEx OpenAPI 股票清單 + 永豐(DJ) K 線 / 季 EPS 爬蟲
from __future__ import annotations

import logging
import math
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime
from typing import Any, Callable

import requests
from lxml import html as lxml_html
from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.services.bulk_write import upsert_many
from backend.services.data_quality import normalize_mixed_volume_units
from backend.services.sql_compat import FOUR_DIGIT_STOCK_SQL

logger = logging.getLogger(__name__)

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": "https://www.sinotrade.com.tw/Stock/Stock_3_1",
}

SINO_BCD_KLINE_URL = "https://stockchannelnew.sinotrade.com.tw/z/BCD/czkc1.djbcd?a={stock_id}&b=D&c={bars}"
SINO_ZCD_EPS_URL = "https://stockchannelnew.sinotrade.com.tw/z/zc/zcd/zcd_{stock_id}.djhtm"

# The production refresh must never replace a complete stock universe with a
# truncated HTTP-200 response.  Tests and small local fixtures can explicitly
# lower this value when they intentionally use a tiny universe.
PRODUCTION_MIN_STOCK_COUNT = 1800

_KLINE_UPSERT_SQL = """
INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume)
VALUES(:date, :stock_id, :open, :high, :low, :close, :volume)
ON CONFLICT(date, stock_id) DO UPDATE SET
  open=excluded.open, high=excluded.high, low=excluded.low,
  close=excluded.close, volume=excluded.volume
"""

_EPS_UPSERT_SQL = """
INSERT INTO quarterly_eps(date, stock_id, eps_basic, eps_diluted, source, year, quarter, updated_at)
VALUES(:date, :stock_id, :eps_basic, :eps_diluted, :source, :year, :quarter, :updated_at)
ON CONFLICT(date, stock_id) DO UPDATE SET
  eps_basic=CASE
    WHEN excluded.source='pe_implied' AND COALESCE(quarterly_eps.source, 'pe_implied') <> 'pe_implied'
      THEN quarterly_eps.eps_basic
    ELSE excluded.eps_basic
  END,
  eps_diluted=CASE
    WHEN excluded.source='pe_implied' AND COALESCE(quarterly_eps.source, 'pe_implied') <> 'pe_implied'
      THEN quarterly_eps.eps_diluted
    ELSE COALESCE(excluded.eps_diluted, quarterly_eps.eps_diluted)
  END,
  source=CASE
    WHEN excluded.source='pe_implied' AND COALESCE(quarterly_eps.source, 'pe_implied') <> 'pe_implied'
      THEN quarterly_eps.source
    ELSE excluded.source
  END,
  year=CASE
    WHEN excluded.source='pe_implied' AND COALESCE(quarterly_eps.source, 'pe_implied') <> 'pe_implied'
      THEN quarterly_eps.year
    ELSE excluded.year
  END,
  quarter=CASE
    WHEN excluded.source='pe_implied' AND COALESCE(quarterly_eps.source, 'pe_implied') <> 'pe_implied'
      THEN quarterly_eps.quarter
    ELSE excluded.quarter
  END,
  updated_at=CASE
    WHEN excluded.source='pe_implied' AND COALESCE(quarterly_eps.source, 'pe_implied') <> 'pe_implied'
      THEN quarterly_eps.updated_at
    ELSE excluded.updated_at
  END
"""

_QUARTER_END = {1: (3, 31), 2: (6, 30), 3: (9, 30), 4: (12, 31)}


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


_ORIGINAL_REQUESTS_GET = requests.get
_HTTP_LOCAL = __import__("threading").local()


def _dj_http_get(url: str, *, timeout: int = 30) -> requests.Response:
    if requests.get is not _ORIGINAL_REQUESTS_GET:
        return requests.get(url, timeout=timeout, verify=True, headers=_HEADERS)
    sess = getattr(_HTTP_LOCAL, "session", None)
    if sess is None:
        sess = requests.Session()
        sess.headers.update(_HEADERS)
        _HTTP_LOCAL.session = sess
    return sess.get(url, timeout=timeout, verify=True)


def _parse_listing_date(raw: Any) -> str | None:
    text_val = str(raw or "").strip()
    if not text_val:
        return None
    normalized = text_val.replace("/", "-").replace(".", "-")
    try:
        if len(normalized) == 8 and normalized.isascii() and normalized.isdigit():
            y = int(normalized[:4])
            if 1900 <= y <= 2200:
                return date(y, int(normalized[4:6]), int(normalized[6:8])).isoformat()
            return None
        if len(normalized) == 7 and normalized.isascii() and normalized.isdigit():
            roc_y = int(normalized[:3])
            if roc_y <= 0:
                return None
            ad_y = roc_y + 1911
            if 1900 <= ad_y <= 2200:
                return date(ad_y, int(normalized[3:5]), int(normalized[5:7])).isoformat()
            return None
        parts = normalized.split("-")
        if len(parts) == 3 and all(p.isascii() and p.isdigit() and len(p) <= 4 for p in parts):
            y = int(parts[0])
            if y <= 0:
                return None
            if y < 1911:
                y += 1911
            if 1900 <= y <= 2200:
                return date(y, int(parts[1]), int(parts[2])).isoformat()
            return None
        if normalized[:10].isascii():
            parsed = date.fromisoformat(normalized[:10])
            if 1900 <= parsed.year <= 2200:
                return parsed.isoformat()
        return None
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# 1) 股票清單：TWSE / TPEx OpenAPI（免 FinMind）
# ---------------------------------------------------------------------------

def _fetch_stock_list_rows(url: str) -> list[dict[str, Any]]:
    """Bound transient exchange failures; never accept an empty universe."""
    for attempt in range(3):
        try:
            response = requests.get(url, timeout=45, verify=True, headers=_HEADERS)
            response.raise_for_status()
            rows = response.json()
            if not isinstance(rows, list) or not rows or not all(isinstance(r, dict) for r in rows):
                raise ValueError("empty or malformed exchange stock list")
            if not any(re.fullmatch(r"[0-9]{4}", str(r.get("公司代號") or r.get("SecuritiesCompanyCode") or "").strip()) for r in rows):
                raise ValueError("exchange stock list contains no four-digit stocks")
            return rows
        except (requests.RequestException, ValueError):
            if attempt == 2:
                raise
            time.sleep(attempt + 1)


def load_stock_list_free(
    db: Session,
    *,
    minimum_stock_count: int = PRODUCTION_MIN_STOCK_COUNT,
) -> dict[str, Any]:
    """從 TWSE / TPEx OpenAPI 載入上市+上櫃公司清單到 stock_basic。"""
    rows: list[dict[str, Any]] = []
    now_s = datetime.now().isoformat(timespec="seconds")
    errors: dict[str, str] = {}

    try:
        arr = _fetch_stock_list_rows(
            "https://openapi.twse.com.tw/v1/opendata/t187ap03_L",
        )
        for r in arr if isinstance(arr, list) else []:
            sid = str(r.get("公司代號") or "").strip()
            if not (sid.isascii() and sid.isdigit() and len(sid) == 4):
                continue
            rows.append({
                "stock_id": sid,
                "name": str(r.get("公司簡稱") or "").strip(),
                "industry": str(r.get("產業別") or "").strip(),
                "type": "twse",
                "list_date": _parse_listing_date(r.get("上市日期") or r.get("DateOfListing")),
                "updated_at": now_s,
            })
    except (requests.RequestException, ValueError) as exc:
        errors["twse"] = type(exc).__name__

    try:
        arr = _fetch_stock_list_rows(
            "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O",
        )
        for r in arr if isinstance(arr, list) else []:
            sid = str(r.get("SecuritiesCompanyCode") or r.get("公司代號") or "").strip()
            if not (sid.isascii() and sid.isdigit() and len(sid) == 4):
                continue
            rows.append({
                "stock_id": sid,
                "name": str(r.get("CompanyAbbreviation") or r.get("公司簡稱") or "").strip(),
                "industry": str(r.get("SecuritiesIndustryCode") or r.get("產業別") or "").strip(),
                "type": "tpex",
                "list_date": _parse_listing_date(r.get("DateOfListing") or r.get("上櫃日期")),
                "updated_at": now_s,
            })
    except (requests.RequestException, ValueError) as exc:
        errors["tpex"] = type(exc).__name__

    if errors:
        return {"loaded": 0, "error": "incomplete official exchange stock lists", "source_errors": errors}

    if not rows:
        return {"loaded": 0, "error": "OpenAPI 無回應"}

    dedup: dict[str, dict[str, Any]] = {}
    for r in rows:
        dedup[r["stock_id"]] = r

    required = max(0, int(minimum_stock_count))
    if len(dedup) < required:
        # Do this check before the first write.  Keeping the previous complete
        # table is safer than mixing a partial new exchange response into it.
        return {
            "loaded": 0,
            "error": "official stock universe is incomplete",
            "twse_tpex_total": len(dedup),
            "required_stock_count": required,
        }

    sql = """
    INSERT INTO stock_basic(stock_id, name, industry, type, list_date, updated_at)
    VALUES(:stock_id, :name, :industry, :type, :list_date, :updated_at)
    ON CONFLICT(stock_id) DO UPDATE SET
      name=excluded.name,
      industry=excluded.industry,
      type=excluded.type,
      list_date=COALESCE(excluded.list_date, stock_basic.list_date),
      updated_at=excluded.updated_at
    """
    n = upsert_many(db, sql, list(dedup.values()))
    return {"loaded": n, "twse_tpex_total": len(dedup)}


# ---------------------------------------------------------------------------
# 2) K 線：永豐 DJ BCD feed（一次最多 ~1280 根日 K ≈ 5 年）
# ---------------------------------------------------------------------------

def _fetch_dj_kline(stock_id: str, bars: int = 1280) -> list[dict[str, Any]]:
    url = SINO_BCD_KLINE_URL.format(stock_id=stock_id, bars=bars)
    r = _dj_http_get(url, timeout=30)
    r.raise_for_status()
    raw = r.text.strip()
    if not raw or "/" not in raw:
        return []
    segments = raw.split(" ")
    if len(segments) < 6:
        return []
    dates = segments[0].split(",")
    opens = segments[1].split(",")
    highs = segments[2].split(",")
    lows = segments[3].split(",")
    closes = segments[4].split(",")
    vols = segments[5].split(",")
    n = min(len(dates), len(opens), len(highs), len(lows), len(closes), len(vols))
    out: list[dict[str, Any]] = []
    for i in range(n):
        try:
            d = datetime.strptime(dates[i], "%Y/%m/%d").date()
        except Exception:
            continue
        o, h, lo, c = (_to_float(opens[i]), _to_float(highs[i]), _to_float(lows[i]), _to_float(closes[i]))
        v = _to_float(vols[i])
        if c is None:
            continue
        out.append({
            "date": d.isoformat(),
            "stock_id": stock_id,
            "open": o, "high": h, "low": lo, "close": c,
            "volume": int(v) if v is not None else None,
        })
    return normalize_mixed_volume_units(out)


def load_sinotrade_kline(
    db: Session,
    stock_ids: list[str],
    bars: int = 1280,
    max_workers: int = 6,
    recompute_indicators: bool = True,
    progress_cb: Callable[[int, int], None] | None = None,
) -> dict[str, Any]:
    """從永豐 DJ feed 抓多檔日 K（約 5 年）並批次寫入 kline_technical。"""
    total_rows = 0
    ok_stocks = 0
    failed: list[str] = []
    done = 0

    def _one(sid: str) -> tuple[str, list[dict[str, Any]]]:
        try:
            return sid, _fetch_dj_kline(sid, bars=bars)
        except Exception:
            return sid, []

    buf: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = [pool.submit(_one, str(s).strip()) for s in stock_ids if str(s).strip()]
        for fut in as_completed(futures):
            sid, rows = fut.result()
            done += 1
            if progress_cb:
                progress_cb(done, len(futures))
            if not rows:
                failed.append(sid)
                continue
            ok_stocks += 1
            buf.extend(rows)
            if len(buf) >= 20000:
                total_rows += upsert_many(db, _KLINE_UPSERT_SQL, buf)
                buf = []
    if buf:
        total_rows += upsert_many(db, _KLINE_UPSERT_SQL, buf)

    ind_updated = 0
    if recompute_indicators and ok_stocks:
        from backend.services.public_data_loader import _recompute_kline_indicators
        ok_ids = [s for s in stock_ids if s not in set(failed)]
        ind_updated = _recompute_kline_indicators(db, ok_ids)

    return {
        "stocks_requested": len(stock_ids),
        "stocks_loaded": ok_stocks,
        "rows_upserted": total_rows,
        "indicators_updated": ind_updated,
        "failed": failed[:20],
        "failed_count": len(failed),
    }


# ---------------------------------------------------------------------------
# 3) 季 EPS：永豐 DJ zcd 頁（20 季單季稅後 EPS ≈ 5 年）
# ---------------------------------------------------------------------------

def _parse_dj_quarterly_eps_html(text_html: str, stock_id: str) -> list[dict[str, Any]]:
    """Parse Sinotrade DJ zcd quarterly EPS table with strict column-header validation."""
    if not text_html or not text_html.strip():
        return []
    try:
        tree = lxml_html.fromstring(text_html)
    except Exception:
        return []

    candidate_tables = tree.xpath("//table[.//tr[td[@class='t3n0']]]")
    if not candidate_tables:
        return []

    # Inspect all inner tables directly owning t3n0 data rows and pick the one
    # whose header row validates both period and after-tax basic EPS columns.
    inner_tables = [
        tbl
        for tbl in candidate_tables
        if tbl.xpath("./tr[td[@class='t3n0']] | ./tbody/tr[td[@class='t3n0']]")
    ]
    tables_to_check = inner_tables if inner_tables else list(reversed(candidate_tables))

    _DISALLOWED_EPS_TOKENS = ("稅前", "稀釋", "停業")

    def _is_valid_basic_eps_header(h_text: str, span: int, needle: str) -> bool:
        return (
            span == 1
            and needle in h_text
            and not any(bad in h_text for bad in _DISALLOWED_EPS_TOKENS)
        )

    def _has_non_unit_colspan(tds: list[Any]) -> bool:
        for td in tds:
            raw_cs = td.get("colspan")
            if raw_cs is None:
                continue
            cs_text = str(raw_cs).strip()
            if not cs_text:
                continue
            if not (cs_text.isascii() and cs_text.isdigit() and len(cs_text) <= 4):
                return True
            try:
                if int(cs_text) != 1:
                    return True
            except ValueError:
                return True
        return False

    now_s = datetime.now().isoformat(timespec="seconds")
    saw_validated_header = False

    for tbl in tables_to_check:
        header_rows = tbl.xpath(
            "./tr[td[@class='t2'] or th] | ./thead/tr[td[@class='t2'] or th] | ./tbody/tr[td[@class='t2'] or th]"
        )
        matched_header: tuple[int, int, int] | None = None
        for htr in header_rows:
            cells = htr.xpath("./th | ./td")
            if not cells:
                continue
            visual_cols: list[tuple[str, int]] = []
            for c in cells:
                raw_cs = str(c.get("colspan") or "1").strip()
                if raw_cs.isascii() and raw_cs.isdigit() and len(raw_cs) <= 4:
                    try:
                        span = int(raw_cs)
                    except ValueError:
                        span = 1
                else:
                    span = 1
                if span < 1 or span > 50:
                    span = 1
                txt = re.sub(r"\s+", "", (c.text_content() or "").strip())
                for _ in range(span):
                    visual_cols.append((txt, span))
            if len(visual_cols) < 3:
                continue

            cand_period = next(
                (i for i, (h, span) in enumerate(visual_cols) if span == 1 and "季別" in h),
                None,
            )
            if (
                cand_period is None
                and visual_cols[0][1] == 1
                and ("季" in visual_cols[0][0] or "期" in visual_cols[0][0])
            ):
                cand_period = 0

            cand_eps = next(
                (
                    i
                    for i, (h, span) in enumerate(visual_cols)
                    if _is_valid_basic_eps_header(h, span, "稅後每股盈餘")
                ),
                None,
            )
            if cand_eps is None:
                cand_eps = next(
                    (
                        i
                        for i, (h, span) in enumerate(visual_cols)
                        if _is_valid_basic_eps_header(h, span, "基本每股盈餘")
                    ),
                    None,
                )
            if cand_eps is None:
                cand_eps = next(
                    (
                        i
                        for i, (h, span) in enumerate(visual_cols)
                        if _is_valid_basic_eps_header(h, span, "每股盈餘")
                    ),
                    None,
                )

            if cand_period is not None and cand_eps is not None and cand_period != cand_eps:
                matched_header = (cand_period, cand_eps, len(visual_cols))
                break

        if matched_header is None:
            continue

        saw_validated_header = True
        period_idx, eps_idx, total_header_span = matched_header
        out: list[dict[str, Any]] = []
        data_rows = tbl.xpath("./tr[td[@class='t3n0']] | ./tbody/tr[td[@class='t3n0']]")
        req_len = max(period_idx, eps_idx) + 1
        for tr in data_rows:
            tds = tr.xpath("./td")
            if len(tds) < req_len or len(tds) != total_header_span or _has_non_unit_colspan(tds):
                continue
            period = (tds[period_idx].text_content() or "").strip()
            m = re.match(r"^(\d{2,3})\.([1-4])Q$", period, flags=re.ASCII)
            if not m:
                continue
            roc_y, q = int(m.group(1)), int(m.group(2))
            if roc_y <= 0:
                continue
            ad_y = roc_y + 1911
            if not (1900 <= ad_y <= 2200):
                continue
            eps = _to_float(tds[eps_idx].text_content())
            if eps is None or not math.isfinite(eps):
                continue
            mm, dd = _QUARTER_END[q]
            out.append({
                "date": date(ad_y, mm, dd).isoformat(),
                "stock_id": stock_id,
                "eps_basic": eps,
                "eps_diluted": None,
                "source": "sinotrade",
                "year": ad_y,
                "quarter": q,
                "updated_at": now_s,
            })
        if out:
            return out

    if not saw_validated_header:
        logger.warning(
            "Skipping Sinotrade DJ EPS parse for %s: missing validated after-tax EPS header",
            stock_id,
        )
    return []


def _fetch_dj_quarterly_eps(stock_id: str) -> list[dict[str, Any]]:
    url = SINO_ZCD_EPS_URL.format(stock_id=stock_id)
    r = _dj_http_get(url, timeout=30)
    r.raise_for_status()
    text_html = r.content.decode("big5", errors="ignore")
    return _parse_dj_quarterly_eps_html(text_html, stock_id)


def load_real_eps_sinotrade(
    db: Session,
    stock_ids: list[str],
    max_workers: int = 6,
    progress_cb: Callable[[int, int], None] | None = None,
) -> dict[str, Any]:
    """從永豐 DJ 季損益頁抓單季稅後 EPS，批次寫入 quarterly_eps。"""
    total_rows = 0
    ok_stocks = 0
    failed: list[str] = []
    done = 0

    def _one(sid: str) -> tuple[str, list[dict[str, Any]]]:
        try:
            return sid, _fetch_dj_quarterly_eps(sid)
        except Exception:
            return sid, []

    buf: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = [pool.submit(_one, str(s).strip()) for s in stock_ids if str(s).strip()]
        for fut in as_completed(futures):
            sid, rows = fut.result()
            done += 1
            if progress_cb:
                progress_cb(done, len(futures))
            if not rows:
                failed.append(sid)
                continue
            ok_stocks += 1
            buf.extend(rows)
            if len(buf) >= 5000:
                total_rows += upsert_many(db, _EPS_UPSERT_SQL, buf)
                buf = []
    if buf:
        total_rows += upsert_many(db, _EPS_UPSERT_SQL, buf)

    return {
        "stocks_requested": len(stock_ids),
        "stocks_loaded": ok_stocks,
        "rows_upserted": total_rows,
        "failed_count": len(failed),
        "failed": failed[:20],
    }


# ---------------------------------------------------------------------------
# 4) 一鍵初始化：清單 -> K 線 -> EPS -> 月均 PE -> 估值快照
# ---------------------------------------------------------------------------

def bootstrap_free_data(
    db: Session,
    limit: int = 0,
    bars: int = 1280,
    max_workers: int = 6,
    progress_cb: Callable[[str, int], None] | None = None,
) -> dict[str, Any]:
    """
    全免費資料一鍵初始化（不需 FinMind token）：
    1. TWSE/TPEx OpenAPI 股票清單
    2. 永豐 DJ 日 K（約 5 年）+ 技術指標
    3. 永豐 DJ 季 EPS（20 季）
    4. 月均 PE + 六階估值快照
    limit>0 時只處理前 N 檔（測試用）。
    """
    def _report(stage: str, pct: int):
        if progress_cb:
            progress_cb(stage, pct)

    _report("載入股票清單", 5)
    stock_list_res = load_stock_list_free(db)
    if stock_list_res.get("error"):
        raise RuntimeError(str(stock_list_res["error"]))

    rows = db.execute(
        text(
            f"""
            SELECT stock_id FROM stock_basic
            WHERE {FOUR_DIGIT_STOCK_SQL}
            ORDER BY stock_id
            """
        )
    ).fetchall()
    sids = [str(r[0]) for r in rows if r and r[0]]
    if limit > 0:
        sids = sids[:limit]

    _report(f"載入 {len(sids)} 檔 K 線（永豐）", 15)
    kline_res = load_sinotrade_kline(
        db, sids, bars=bars, max_workers=max_workers,
        progress_cb=lambda i, n: _report(f"K 線 {i}/{n}", 15 + int(i / max(n, 1) * 40)),
    )

    _report("補抓三大法人（TWSE 公開）", 56)
    inst_res: dict[str, Any] = {"skipped": True}
    latest_d = None
    latest_row = db.execute(text("SELECT MAX(date) FROM kline_technical")).fetchone()
    if latest_row and latest_row[0]:
        from datetime import date as _date, timedelta as _td
        from backend.services.public_data_loader import load_twse_public_data

        latest_d = latest_row[0]
        if isinstance(latest_d, str):
            latest_d = _date.fromisoformat(latest_d)
        inst_start = latest_d - _td(days=35)
        inst_res = load_twse_public_data(db, inst_start, latest_d, max_workers=max_workers)

    _report("載入季 EPS（永豐）", 58)
    eps_res = load_real_eps_sinotrade(
        db, sids, max_workers=max_workers,
        progress_cb=lambda i, n: _report(f"EPS {i}/{n}", 58 + int(i / max(n, 1) * 25)),
    )

    _report("計算月均 PE", 85)
    from backend.services.valuation_engine import build_monthly_pe, rebuild_valuation_snapshot
    pe_res = build_monthly_pe(db, years=5, as_of=latest_d)

    _report("重建估值快照", 93)
    snap_res = rebuild_valuation_snapshot(db, as_of=latest_d)

    try:
        from backend.services.screen_cache import invalidate_range
        # load_twse_public_data refreshes an overlap window, so every derived
        # screen snapshot in that window must be recomputed.  Invalidating only
        # latest_d leaves stale historical dates queryable by as_of.
        if latest_d is not None:
            invalidate_range(db, latest_d - _td(days=35), latest_d)
    except Exception:
        pass

    _report("完成", 100)
    return {
        "stock_list": stock_list_res,
        "kline": kline_res,
        "institutional": inst_res,
        "eps": eps_res,
        "monthly_pe": pe_res,
        "valuation": snap_res,
    }
