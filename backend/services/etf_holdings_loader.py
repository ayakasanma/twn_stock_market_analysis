# backend/services/etf_holdings_loader.py
# ETF 每日持股進出追蹤（仿 xiaoyu-etf 籌碼小宇）
#
# 資料來源（全免費、穩定）：
#   1. ETF 清單：TWSE OpenAPI t187ap47_L（上市 ETF 基本資料，含主動式標記）
#   2. 每日持股：MoneyDJ ETF 持股明細頁 Basic0007B（每日更新，含權重與持有股數）
#   3. 歷史回補：GitHub active-etf-crawler 公開 CSV 快照（4 檔主動式 ETF，約 40 個交易日）
#   4. 進出估值：增減股數 × 當日收盤價（近似 VWAP）
from __future__ import annotations

import csv
import io
import math
import re
import time
from bisect import bisect_right
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from fractions import Fraction
from typing import Any, Callable

import requests
from sqlalchemy import bindparam, text
from sqlalchemy.orm import Session

from backend.services.bulk_write import upsert_many

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
}

TWSE_ETF_LIST_URL = "https://openapi.twse.com.tw/v1/opendata/t187ap47_L"
ETF_MASTER_MIN_ROWS = 100
ETF_MASTER_MIN_RETAIN_RATIO = 0.80
MONEYDJ_HOLDINGS_URL = "https://www.moneydj.com/ETF/X/Basic/Basic0007B.xdjhtm?etfid={etf_id}.TW"
MONEYDJ_FETCH_MAX_ATTEMPTS = 3
MONEYDJ_RETRY_BACKOFF_SECONDS = 0.5
GITHUB_ACTIVE_ETF_REPO = "https://api.github.com/repos/zrkluke/active-etf-crawler/contents/data"
GITHUB_ACTIVE_ETF_RAW = (
    "https://raw.githubusercontent.com/zrkluke/active-etf-crawler/main/data/{sym}/snapshots/{fname}"
)
GITHUB_TRACKED_ETFS = ("00981A", "00991A", "00992A", "00403A")

_ETF_THEME_RULES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("高股息", "高息", "股利", "優息", "填息"), "高股息"),
    (("半導體",), "半導體"),
    (("AI", "人工智慧"), "AI 與算力"),
    (("科技", "電子"), "科技成長"),
    (("金融",), "金融"),
    (("電動車", "新能源", "綠能"), "電動車與綠能"),
    (("ESG", "永續", "低碳"), "ESG 永續"),
    (("台灣50", "臺灣50", "台50", "臺50", "市值", "大盤"), "台灣大型權值"),
    (("中型100", "中小型"), "台灣中小型"),
)

_KNOWN_MULTI_CHAR_ISSUERS: tuple[str, ...] = (
    # Longest first so 4-char names match before 3-char / 2-char fallback
    "華南永昌",
    "中國信託",
    "富蘭克林",
    "鋒裕匯理",
    "保德信",
    "貝萊德",
    "路博邁",
    "施羅德",
    "第一金",
    "大華銀",
)


def _parse_etf_issuer(short_name: str) -> str:
    s = str(short_name or "").strip()
    if s.startswith("主動"):
        s = s[2:].strip()
    if not s:
        return ""
    for prefix in _KNOWN_MULTI_CHAR_ISSUERS:
        if s.startswith(prefix):
            return prefix
    m = re.match(r"^(.{2})", s)
    return m.group(1) if m else s

_ETF_UPSERT_SQL = """
INSERT INTO etf_basic(etf_id, name, full_name, issuer, fund_type, is_active, is_domestic,
                      listed_date, units_outstanding, updated_at)
VALUES(:etf_id, :name, :full_name, :issuer, :fund_type, :is_active, :is_domestic,
       :listed_date, :units_outstanding, :updated_at)
ON CONFLICT(etf_id) DO UPDATE SET
  name=excluded.name, full_name=excluded.full_name, issuer=excluded.issuer,
  fund_type=excluded.fund_type, is_active=excluded.is_active, is_domestic=excluded.is_domestic,
  listed_date=excluded.listed_date, units_outstanding=excluded.units_outstanding,
  updated_at=excluded.updated_at
"""

_HOLDING_UPSERT_SQL = """
INSERT INTO etf_holdings(date, etf_id, stock_id, stock_name, weight_pct, shares, updated_at)
VALUES(:date, :etf_id, :stock_id, :stock_name, :weight_pct, :shares, :updated_at)
ON CONFLICT(date, etf_id, stock_id) DO UPDATE SET
  stock_name=excluded.stock_name, weight_pct=excluded.weight_pct,
  shares=excluded.shares, updated_at=excluded.updated_at
"""

_HOLDING_ROW_RE = re.compile(
    r"<tr[^>]*>\s*<td[^>]*>\s*<a[^>]*>(?P<name>.*?)\((?P<symbol>\d{4,6})\.TW\)</a>\s*</td>\s*"
    r"<td[^>]*>\s*(?P<weight>[\d.]+)\s*</td>\s*"
    r"<td[^>]*>\s*(?P<shares>[\d,]+)\s*</td>",
    re.IGNORECASE | re.DOTALL,
)
_DATA_DATE_RE = re.compile(r"資料日期\s*[:：]\s*(\d{4}/\d{2}/\d{2})")


def _roc_to_iso(raw: str | None) -> str | None:
    """民國年 YYYMMDD -> ISO date 字串。"""
    s = str(raw or "").strip()
    if not (s.isdigit() and len(s) == 7):
        return None
    try:
        return date(int(s[:3]) + 1911, int(s[3:5]), int(s[5:7])).isoformat()
    except Exception:
        return None


# ---------------------------------------------------------------------------
# 1) ETF 清單（TWSE OpenAPI）
# ---------------------------------------------------------------------------

def load_etf_list(db: Session) -> dict[str, Any]:
    """從 TWSE OpenAPI 載入上市 ETF 清單（含主動式標記、發行單位數）。"""
    now_s = datetime.now().isoformat(timespec="seconds")
    response = requests.get(TWSE_ETF_LIST_URL, timeout=45, headers=_HEADERS)
    response.raise_for_status()
    arr = response.json()
    if not isinstance(arr, list):
        raise ValueError("TWSE ETF master returned a non-list payload; existing cache preserved")
    rows: list[dict[str, Any]] = []
    for r in arr:
        if not isinstance(r, dict):
            continue
        etf_id = str(r.get("基金代號") or "").strip()
        if not etf_id:
            continue
        fund_type = str(r.get("基金類型") or "").strip()
        full_name = str(r.get("基金中文名稱") or "").strip()
        # 發行商取簡稱第一段（含多字投信名稱，如「主動保德信...」-> 保德信、「主動統一台股增長」-> 統一）
        short = str(r.get("基金簡稱") or "").strip()
        issuer = _parse_etf_issuer(short)
        try:
            units = float(str(r.get("發行單位數/轉換數") or "").replace(",", "") or 0)
        except Exception:
            units = 0.0
        rows.append({
            "etf_id": etf_id,
            "name": short,
            "full_name": full_name,
            "issuer": issuer,
            "fund_type": fund_type,
            "is_active": 1 if "主動式" in fund_type else 0,
            "is_domestic": 0 if r.get("是否包含國外成分股") == "是" else 1,
            "listed_date": _roc_to_iso(r.get("上市日期")),
            "units_outstanding": units,
            "updated_at": now_s,
        })
    staged_by_id: dict[str, dict[str, Any]] = {}
    for row in rows:
        etf_id = str(row["etf_id"])
        previous = staged_by_id.get(etf_id)
        if previous is not None and previous != row:
            raise ValueError(f"TWSE ETF master returned conflicting duplicate row for {etf_id}")
        staged_by_id[etf_id] = row
    rows = list(staged_by_id.values())

    previous_count = int(db.execute(text("SELECT COUNT(*) FROM etf_basic")).scalar() or 0)
    minimum_rows = max(
        ETF_MASTER_MIN_ROWS,
        math.ceil(previous_count * ETF_MASTER_MIN_RETAIN_RATIO) if previous_count else 0,
    )
    if len(rows) < minimum_rows:
        raise ValueError(
            f"TWSE ETF master is incomplete: {len(rows)} rows; required {minimum_rows}; "
            "existing cache preserved"
        )

    ids = sorted(staged_by_id)
    delete_stale = text("DELETE FROM etf_basic WHERE etf_id NOT IN :ids").bindparams(
        bindparam("ids", expanding=True)
    )
    try:
        upsert_many(db, _ETF_UPSERT_SQL, rows, commit=False)
        deleted = int(db.execute(delete_stale, {"ids": ids}).rowcount or 0)
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {
        "status": "success",
        "source": "TWSE OpenAPI t187ap47_L",
        "source_url": TWSE_ETF_LIST_URL,
        "etf_count": len(rows),
        "active_count": sum(r["is_active"] for r in rows),
        "previous_etf_count": previous_count,
        "minimum_etf_count": minimum_rows,
        "stale_rows_pruned": deleted,
        "updated_at": now_s,
    }


def select_tracked_etf_ids(
    db: Session,
    include_passive: bool = True,
    passive_limit: int = 30,
) -> list[str]:
    """
    要追蹤持股的 ETF：
    - 全部國內成分主動式 ETF（每日揭露全持股，是本功能核心）
    - 可選：規模前 N 大的國內成分被動股票 ETF（0050/0056/00878 等）
    """
    active = db.execute(
        text(
            """
            SELECT etf_id FROM etf_basic
            WHERE is_active=1 AND is_domestic=1 AND fund_type LIKE '%股票%'
            ORDER BY etf_id
            """
        )
    ).fetchall()
    ids = [str(r[0]) for r in active]
    if include_passive and passive_limit > 0:
        passive = db.execute(
            text(
                """
                SELECT etf_id FROM etf_basic
                WHERE is_active=0 AND is_domestic=1 AND fund_type LIKE '%股票%'
                  AND fund_type NOT LIKE '%期貨%' AND fund_type NOT LIKE '%槓桿%'
                  AND fund_type NOT LIKE '%反向%'
                ORDER BY units_outstanding DESC
                LIMIT :n
                """
            ),
            {"n": passive_limit},
        ).fetchall()
        ids.extend(str(r[0]) for r in passive if str(r[0]) not in set(ids))
    return ids


_TRACKED_BASIC_COLUMNS = frozenset(
    {"etf_id", "is_active", "is_domestic", "fund_type", "units_outstanding"}
)


def _etf_basic_columns(db: Session) -> set[str]:
    try:
        return {
            str(r[1])
            for r in db.execute(text("PRAGMA table_info(etf_basic)")).fetchall()
            if r and len(r) > 1 and r[1]
        }
    except Exception:
        return set()


def _has_etf_basic_rows(db: Session) -> bool:
    try:
        return db.execute(text("SELECT 1 FROM etf_basic LIMIT 1")).fetchone() is not None
    except Exception:
        return False


def _has_twse_classified_etf_basic(db: Session) -> bool:
    try:
        return (
            db.execute(
                text(
                    """
                    SELECT 1 FROM etf_basic
                    WHERE fund_type LIKE '%基金%'
                       OR fund_type LIKE '%ETF%'
                       OR fund_type LIKE '%股票%'
                       OR fund_type LIKE '%債券%'
                       OR fund_type LIKE '%期貨%'
                       OR fund_type LIKE '%指數%'
                       OR fund_type LIKE '%槓桿%'
                       OR fund_type LIKE '%反向%'
                    LIMIT 1
                    """
                )
            ).fetchone()
            is not None
        )
    except Exception:
        return False


def _scoped_etf_ids(
    db: Session,
    *,
    include_passive: bool = True,
    passive_limit: int = 30,
) -> list[str] | None:
    """Return sorted tracked ETF IDs when `etf_basic` is TWSE-classified; else None.

    Returns ``[]`` (never ``None``) when ``etf_basic`` holds real TWSE-classified
    rows (e.g. bond/foreign/leveraged/inverse ETFs) with zero tracked domestic
    equity ETFs, preventing untracked leaks while keeping minimal/empty/synthetic
    English ``fund_type='equity'`` fixtures on the unscoped fallback.
    """
    cols = _etf_basic_columns(db)
    if not _TRACKED_BASIC_COLUMNS.issubset(cols):
        return None
    tracked = select_tracked_etf_ids(
        db,
        include_passive=include_passive,
        passive_limit=passive_limit,
    )
    if tracked:
        return sorted(set(tracked))
    if _has_twse_classified_etf_basic(db):
        return []
    return None


# ---------------------------------------------------------------------------
# 2) MoneyDJ 每日持股
# ---------------------------------------------------------------------------

def _is_transient_moneydj_error(exc: Exception) -> bool:
    if isinstance(exc, requests.HTTPError):
        resp = exc.response
        code = int(resp.status_code) if resp is not None and resp.status_code is not None else 0
        return code == 429 or 500 <= code < 600
    if isinstance(
        exc,
        (
            requests.exceptions.InvalidURL,
            requests.exceptions.MissingSchema,
            requests.exceptions.InvalidSchema,
        ),
    ):
        return False
    return isinstance(exc, requests.RequestException)


def fetch_moneydj_holdings(
    etf_id: str,
    timeout: int = 30,
    *,
    max_attempts: int = MONEYDJ_FETCH_MAX_ATTEMPTS,
    retry_backoff_seconds: float = MONEYDJ_RETRY_BACKOFF_SECONDS,
    sleep_fn: Callable[[float], None] | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """抓取單一 ETF 的 MoneyDJ 持股明細（對暫時性網路/429/5xx 錯誤做有限次重試）。回傳 (資料日期 ISO, rows)。"""
    url = MONEYDJ_HOLDINGS_URL.format(etf_id=etf_id)
    attempts = max(1, min(int(max_attempts), 5))
    backoff = max(0.0, float(retry_backoff_seconds))
    sleeper = sleep_fn if sleep_fn is not None else time.sleep
    resp: requests.Response | None = None
    for attempt in range(1, attempts + 1):
        try:
            resp = requests.get(url, timeout=timeout, headers=_HEADERS)
            resp.raise_for_status()
            break
        except Exception as exc:
            if attempt >= attempts or not _is_transient_moneydj_error(exc):
                raise
            if backoff > 0:
                sleeper(min(backoff * (2 ** (attempt - 1)), 5.0))
    assert resp is not None
    # MoneyDJ 未在 header 宣告 charset，requests 會誤判為 ISO-8859-1
    resp.encoding = "utf-8"
    page = resp.text
    m = _DATA_DATE_RE.search(page)
    if not m:
        raise ValueError(f"{etf_id}: MoneyDJ 頁面找不到資料日期（版型可能變更）")
    data_date = datetime.strptime(m.group(1), "%Y/%m/%d").date().isoformat()
    rows: list[dict[str, Any]] = []
    for match in _HOLDING_ROW_RE.finditer(page):
        rows.append({
            "stock_id": match.group("symbol"),
            "stock_name": re.sub(r"<[^>]+>", "", match.group("name")).strip(),
            "weight_pct": float(match.group("weight")),
            "shares": float(match.group("shares").replace(",", "")),
        })
    if not rows:
        raise ValueError(f"{etf_id}: MoneyDJ 頁面找不到持股列（版型可能變更或無國內持股）")
    return data_date, rows


def load_etf_holdings(
    db: Session,
    etf_ids: list[str] | None = None,
    include_passive: bool = True,
    passive_limit: int = 30,
    max_workers: int = 4,
    progress_cb: Callable[[int, int], None] | None = None,
) -> dict[str, Any]:
    """抓取追蹤清單所有 ETF 的最新持股快照並原子性 UPSERT 與清理同日過期列。"""
    if etf_ids is None:
        etf_ids = select_tracked_etf_ids(db, include_passive, passive_limit)
    else:
        etf_ids = list(etf_ids)
    now_s = datetime.now().isoformat(timespec="seconds")
    ok, failed = 0, []
    upserted = 0
    stale_rows_pruned = 0
    results: list[tuple[str, str, list[dict[str, Any]]]] = []

    def _one(eid: str):
        # 輕微節流避免對 MoneyDJ 造成壓力
        time.sleep(0.2)
        return eid, *fetch_moneydj_holdings(eid)

    if etf_ids:
        with ThreadPoolExecutor(max_workers=max(1, min(max_workers, 6))) as pool:
            futures = {pool.submit(_one, eid): eid for eid in etf_ids}
            done = 0
            for fut in as_completed(futures):
                eid = futures[fut]
                done += 1
                if progress_cb:
                    progress_cb(done, len(etf_ids))
                try:
                    _, data_date, rows = fut.result()
                    results.append((eid, data_date, rows))
                except Exception as exc:
                    failed.append({"etf_id": eid, "error": str(exc)[:200]})

    delete_stale_sql = text(
        "DELETE FROM etf_holdings "
        "WHERE date = :d AND etf_id = :e AND stock_id NOT IN :sids"
    ).bindparams(bindparam("sids", expanding=True))
    try:
        for eid, data_date, rows in results:
            batch = [
                {
                    "date": data_date,
                    "etf_id": eid,
                    "stock_id": str(r["stock_id"]).strip(),
                    "stock_name": r["stock_name"],
                    "weight_pct": r["weight_pct"],
                    "shares": r["shares"],
                    "updated_at": now_s,
                }
                for r in rows
                if str(r.get("stock_id") or "").strip()
            ]
            parsed_sids = sorted({item["stock_id"] for item in batch})
            if not parsed_sids:
                continue
            upsert_many(db, _HOLDING_UPSERT_SQL, batch, commit=False)
            deleted = int(
                db.execute(
                    delete_stale_sql,
                    {"d": data_date, "e": eid, "sids": parsed_sids},
                ).rowcount
                or 0
            )
            stale_rows_pruned += deleted
            upserted += len(batch)
            ok += 1
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {
        "etf_requested": len(etf_ids),
        "etf_loaded": ok,
        "holdings_upserted": upserted,
        "stale_rows_pruned": stale_rows_pruned,
        "failed": failed,
    }


# ---------------------------------------------------------------------------
# 3) 查詢：持股進出 diff / 個股買賣超排行 / 反查
# ---------------------------------------------------------------------------

def _close_price_map(db: Session, d: str) -> dict[str, float]:
    try:
        floor_d = (date.fromisoformat(str(d)[:10]) - timedelta(days=10)).isoformat()
    except ValueError:
        floor_d = str(d)[:10]
    rows = db.execute(
        text(
            """
            SELECT k.stock_id, k.close
            FROM kline_technical k
            JOIN (
              SELECT stock_id, MAX(date) AS max_date
              FROM kline_technical
              WHERE date BETWEEN :sd AND :ed
                AND close IS NOT NULL AND typeof(close) IN ('integer', 'real') AND close > 0 AND close < 9e999
                AND volume IS NOT NULL AND typeof(volume) IN ('integer', 'real') AND volume > 0 AND volume < 9e999
              GROUP BY stock_id
            ) latest ON latest.stock_id = k.stock_id AND latest.max_date = k.date
            WHERE k.close IS NOT NULL AND typeof(k.close) IN ('integer', 'real') AND k.close > 0 AND k.close < 9e999
            """
        ),
        {"sd": floor_d, "ed": str(d)[:10]},
    ).fetchall()
    out_prices: dict[str, float] = {}
    for r in rows:
        if not r or not r[0] or r[1] is None:
            continue
        try:
            pv = float(r[1])
        except (TypeError, ValueError):
            continue
        if math.isfinite(pv) and pv > 0.0:
            out_prices[str(r[0])] = pv
    return out_prices


def _prev_holding_date(db: Session, etf_id: str, d: str) -> str | None:
    row = db.execute(
        text("SELECT MAX(date) FROM etf_holdings WHERE etf_id=:e AND date < :d"),
        {"e": etf_id, "d": d},
    ).fetchone()
    return str(row[0]) if row and row[0] else None


def _normalize_as_of(as_of: date | datetime | str | None) -> str | None:
    if as_of is None:
        return None
    if isinstance(as_of, datetime):
        return as_of.date().isoformat()
    if isinstance(as_of, date):
        return as_of.isoformat()
    raw = str(as_of).strip()
    if not raw:
        return None
    return date.fromisoformat(raw[:10]).isoformat()


def latest_holding_date(
    db: Session,
    etf_id: str | None = None,
    as_of: date | str | None = None,
) -> str | None:
    as_of_iso = _normalize_as_of(as_of)
    clauses: list[str] = []
    params: dict[str, Any] = {}
    if etf_id:
        clauses.append("etf_id = :e")
        params["e"] = etf_id
    if as_of_iso is not None:
        clauses.append("date <= :as_of")
        params["as_of"] = as_of_iso
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    row = db.execute(text(f"SELECT MAX(date) FROM etf_holdings {where_sql}"), params).fetchone()
    return str(row[0]) if row and row[0] else None


def etf_holdings_diff(
    db: Session,
    etf_id: str,
    as_of: str | date | None = None,
    *,
    closes_cache: dict[str, dict[str, float]] | None = None,
) -> dict[str, Any]:
    """單一 ETF 最新快照 vs 前一快照的持股增減，含估值（增減股數 × 收盤價）。"""
    if as_of is not None:
        if isinstance(as_of, datetime):
            d = as_of.date().isoformat()
        elif isinstance(as_of, date):
            d = as_of.isoformat()
        else:
            raw_d = str(as_of).strip()
            try:
                d = date.fromisoformat(raw_d).isoformat()
            except ValueError:
                return {
                    "etf_id": etf_id,
                    "as_of": None,
                    "prev_date": None,
                    "is_baseline": True,
                    "net_buy_value": None,
                    "changed_count": 0,
                    "items": [],
                    "message": "無效的快照日期格式",
                }
    else:
        d = latest_holding_date(db, etf_id)
    if not d:
        return {"etf_id": etf_id, "as_of": None, "items": [], "message": "尚無持股資料"}
    cur_rows = db.execute(
        text(
            """
            SELECT stock_id, stock_name, weight_pct, shares FROM etf_holdings
            WHERE etf_id=:e AND date=:d
            """
        ),
        {"e": etf_id, "d": d},
    ).fetchall()
    if not cur_rows:
        return {
            "etf_id": etf_id,
            "as_of": d,
            "prev_date": None,
            "is_baseline": True,
            "net_buy_value": None,
            "changed_count": 0,
            "items": [],
            "message": "指定日期尚無該 ETF 持股快照",
        }
    prev_d = _prev_holding_date(db, etf_id, d)
    cur = {
        str(r[0]): {
            "name": r[1],
            "weight": _optional_finite_float(r[2]),
            "shares": _finite_float(r[3], 0.0),
        }
        for r in cur_rows
    }
    prev: dict[str, dict[str, Any]] = {}
    if prev_d:
        prev_rows = db.execute(
            text(
                """
                SELECT stock_id, stock_name, weight_pct, shares FROM etf_holdings
                WHERE etf_id=:e AND date=:d
                """
            ),
            {"e": etf_id, "d": prev_d},
        ).fetchall()
        prev = {
            str(r[0]): {
                "name": r[1],
                "weight": _optional_finite_float(r[2]),
                "shares": _finite_float(r[3], 0.0),
            }
            for r in prev_rows
        }
    if closes_cache is not None:
        closes = closes_cache.get(d)
        if closes is None:
            closes = _close_price_map(db, d)
            closes_cache[d] = closes
    else:
        closes = _close_price_map(db, d)

    # 首個快照無前一日可比：全部標記 baseline，不計進出估值
    baseline = prev_d is None
    items: list[dict[str, Any]] = []
    for sid in sorted(set(cur) | set(prev)):
        c, p = cur.get(sid), prev.get(sid)
        cur_sh = c["shares"] if c else 0.0
        prev_sh = p["shares"] if p else 0.0
        raw_chg = 0.0 if baseline else (cur_sh - prev_sh)
        chg = raw_chg if math.isfinite(raw_chg) else 0.0
        if baseline:
            status = "baseline"
        elif c and p:
            status = "increased" if chg > 0 else ("decreased" if chg < 0 else "unchanged")
        elif c:
            status = "added"
        else:
            status = "removed"
        price = _optional_finite_float(closes.get(sid))
        change_value: int | None = None
        if price is not None and not baseline and math.isfinite(raw_chg):
            raw_val = chg * price
            if math.isfinite(raw_val):
                change_value = round(raw_val)
        items.append({
            "stock_id": sid,
            "stock_name": (c or p or {}).get("name", ""),
            "prev_shares": prev_sh,
            "cur_shares": cur_sh,
            "change_shares": chg if math.isfinite(raw_chg) else None,
            "change_value": change_value,
            "cur_weight_pct": c["weight"] if c else None,
            "prev_weight_pct": p["weight"] if p else None,
            "close": price,
            "status": status,
        })
    if baseline:
        items.sort(
            key=lambda x: (
                x.get("cur_weight_pct") is None,
                -_finite_float(x.get("cur_weight_pct"), 0.0),
                str(x["stock_id"]),
            )
        )
    else:
        items.sort(
            key=lambda x: (
                -abs(_finite_float(x.get("change_value"), 0.0)),
                x.get("cur_weight_pct") is None,
                -_finite_float(x.get("cur_weight_pct"), 0.0),
                str(x["stock_id"]),
            )
        )
    changed_items = [] if baseline else [x for x in items if x["status"] != "unchanged"]
    changed_count = len(changed_items)
    priced_changed_values = [
        int(x["change_value"])
        for x in changed_items
        if isinstance(x.get("change_value"), int) and not isinstance(x.get("change_value"), bool)
    ]
    if baseline:
        net_value: int | None = None
    elif changed_count == 0:
        net_value = 0
    elif not priced_changed_values:
        net_value = None
    else:
        net_value = sum(priced_changed_values)
    return {
        "etf_id": etf_id,
        "as_of": d,
        "prev_date": prev_d,
        "is_baseline": baseline,
        "net_buy_value": net_value,
        "changed_count": changed_count,
        "items": items,
    }


def etf_data_status(db: Session) -> dict[str, Any]:
    """ETF 資料庫狀態摘要，供前端判斷是否需要初始化。"""
    basic_n = int(db.execute(text("SELECT COUNT(*) FROM etf_basic")).fetchone()[0] or 0)
    holdings_n = int(db.execute(text("SELECT COUNT(*) FROM etf_holdings")).fetchone()[0] or 0)
    etf_n = int(db.execute(text("SELECT COUNT(DISTINCT etf_id) FROM etf_holdings")).fetchone()[0] or 0)
    latest = latest_holding_date(db)
    snap_n = int(
        db.execute(text("SELECT COUNT(DISTINCT date) FROM etf_holdings")).fetchone()[0] or 0
    )
    return {
        "etf_basic_count": basic_n,
        "holdings_rows": holdings_n,
        "etf_with_holdings": etf_n,
        "latest_date": latest,
        "snapshot_days": snap_n,
        "needs_load": holdings_n == 0,
        "can_compare": snap_n >= 2,
    }


def etf_overview(db: Session, only_active: bool | None = None) -> list[dict[str, Any]]:
    """所有追蹤中 ETF 的卡片列表：最新持股日、持股數、當日淨買賣估值或重倉股。"""
    scoped_ids = _scoped_etf_ids(db)
    if scoped_ids == []:
        return []
    has_basic = True if scoped_ids is not None else _has_etf_basic_rows(db)
    basic_join = (
        "JOIN etf_basic b ON b.etf_id = h.etf_id"
        if has_basic
        else "LEFT JOIN etf_basic b ON b.etf_id = h.etf_id"
    )
    is_active_expr = "b.is_active" if has_basic else "COALESCE(b.is_active, 0)"
    name_expr = "b.name" if has_basic else "COALESCE(b.name, h.etf_id)"
    issuer_expr = "b.issuer" if has_basic else "COALESCE(b.issuer, '')"
    cond = ""
    if only_active is True:
        cond = f"AND {is_active_expr}=1"
    elif only_active is False:
        cond = f"AND {is_active_expr}=0"
    scoped_cond = "AND h.etf_id IN :scoped_ids" if scoped_ids is not None else ""
    stmt = text(
        f"""
        SELECT DISTINCT h.etf_id, {name_expr}, {issuer_expr}, {is_active_expr}
        FROM etf_holdings h
        {basic_join}
        WHERE 1=1 {cond} {scoped_cond}
        ORDER BY {is_active_expr} DESC, h.etf_id
        """
    )
    params: dict[str, Any] = {}
    if scoped_ids is not None:
        stmt = stmt.bindparams(bindparam("scoped_ids", expanding=True))
        params["scoped_ids"] = scoped_ids
    etfs = db.execute(stmt, params).fetchall()
    closes_cache: dict[str, dict[str, float]] = {}
    out: list[dict[str, Any]] = []
    for eid, name, issuer, is_active in etfs:
        diff = etf_holdings_diff(db, str(eid), closes_cache=closes_cache)
        baseline = bool(diff.get("is_baseline"))
        top_in = [x for x in diff["items"] if (x["change_value"] or 0) > 0][:3]
        top_out = [x for x in diff["items"] if (x["change_value"] or 0) < 0][:3]
        current_holdings = [x for x in diff["items"] if x.get("status") != "removed"]
        weighted_holdings = sorted(
            (x for x in current_holdings if _optional_finite_float(x.get("cur_weight_pct")) is not None),
            key=lambda x: (-_finite_float(x.get("cur_weight_pct"), 0.0), str(x["stock_id"])),
        )
        top_holdings = [
            {
                "stock_id": x["stock_id"],
                "stock_name": x["stock_name"],
                "weight_pct": x["cur_weight_pct"],
            }
            for x in weighted_holdings[:3]
        ]
        out.append({
            "etf_id": str(eid),
            "name": name,
            "issuer": issuer,
            "is_active": bool(is_active),
            "as_of": diff["as_of"],
            "is_baseline": baseline,
            "net_buy_value": diff.get("net_buy_value"),
            "changed_count": diff.get("changed_count"),
            "holdings_count": len(current_holdings),
            "top_holdings": top_holdings,
            "top_buys": [
                {"stock_id": x["stock_id"], "stock_name": x["stock_name"], "value": x["change_value"]}
                for x in top_in
            ],
            "top_sells": [
                {"stock_id": x["stock_id"], "stock_name": x["stock_name"], "value": x["change_value"]}
                for x in top_out
            ],
        })
    return out


def _clamp(value: float, low: float = 0.0, high: float = 100.0) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return float(low)
    if math.isnan(v):
        return float(low)
    if v < low:
        return float(low)
    if v > high:
        return float(high)
    return v


def _is_bool_like(value: Any) -> bool:
    return isinstance(value, bool) or (
        type(value).__name__ == "bool" and getattr(type(value), "__module__", "") == "numpy"
    )


def _optional_finite_float(value: Any) -> float | None:
    if value is None or _is_bool_like(value):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def _finite_float(value: Any, default: float = 0.0) -> float:
    out = _optional_finite_float(value)
    return out if out is not None else default


def _exact_finite_sum(values: list[float]) -> float | None:
    """Compute an exact, order-independent finite float sum.

    Uses ``math.fsum`` on the fast path and falls back to exact rational
    ``Fraction`` summation when CPython's ``fsum`` hits an intermediate
    overflow on canceling extremes (e.g. ``[1e308, 1e308, -1e308]``).
    """
    if not values:
        return 0.0
    if any(not math.isfinite(v) for v in values):
        return None
    try:
        total = math.fsum(values)
    except OverflowError:
        try:
            total = float(sum((Fraction(v) for v in values), Fraction(0)))
        except (OverflowError, ValueError):
            return None
    if not math.isfinite(total):
        return None
    return 0.0 if total == 0.0 else total


def _usable_market_view(view: Any) -> bool:
    if not isinstance(view, dict) or view.get("stance") not in {"bullish", "bearish"}:
        return False
    return _optional_finite_float(view.get("score")) is not None


def _theme_needle_matches(upper_name: str, needle: str) -> bool:
    token = str(needle).upper()
    if token.isascii() and token.isalpha():
        return re.search(rf"(?<![A-Z]){re.escape(token)}(?![A-Z])", upper_name) is not None
    return token in upper_name


def _etf_theme(name: str, weighted_groups: dict[str, float], *, is_active: bool) -> str:
    normalized = str(name or "")
    upper_name = normalized.upper()
    for needles, label in _ETF_THEME_RULES:
        if any(_theme_needle_matches(upper_name, needle) for needle in needles):
            return label
    dominant = max(weighted_groups, key=weighted_groups.get) if weighted_groups else ""
    if dominant:
        return f"主動・{dominant}" if is_active else dominant
    return "主動選股" if is_active else "台股綜合"


def _recommendation_action(score: float, coverage_ratio: float, freshness: str) -> str:
    if coverage_ratio < 0.45 or freshness == "stale":
        return "資料待補"
    if score >= 68:
        return "優先布局"
    if score >= 58:
        return "分批觀察"
    if score >= 48:
        return "中性配置"
    return "暫緩"


def _kline_valid_ohlcv_sql(db: Session, alias: str = "") -> str:
    try:
        kline_cols = {
            str(r[1])
            for r in db.execute(text("PRAGMA table_info(kline_technical)")).fetchall()
            if r and len(r) > 1 and r[1]
        }
    except Exception:
        kline_cols = set()
    prefix = f"{alias}." if alias else ""
    parts = [
        f"{prefix}date IS NOT NULL",
        f"typeof({prefix}date) = 'text'",
        f"{prefix}date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*'",
    ]
    for col in ("open", "high", "low", "close", "volume"):
        if not kline_cols or col in kline_cols:
            parts.append(
                f"{prefix}{col} IS NOT NULL AND typeof({prefix}{col}) IN ('integer', 'real') "
                f"AND {prefix}{col} > 0 AND {prefix}{col} < 9e999"
            )
    return " AND ".join(parts)


def valid_kline_session_dates(
    db: Session,
    *,
    up_to: date | datetime | str | None = None,
) -> list[str]:
    """Return sorted ascending distinct valid ISO trading dates from `kline_technical` (PIT-safe)."""
    up_to_iso = _normalize_as_of(up_to)
    up_to_filter = "AND date <= :up_to" if up_to_iso is not None else ""
    params: dict[str, Any] = {"up_to": up_to_iso} if up_to_iso is not None else {}
    try:
        rows = db.execute(
            text(
                f"""
                SELECT DISTINCT date FROM kline_technical
                WHERE {_kline_valid_ohlcv_sql(db)}
                  {up_to_filter}
                ORDER BY date ASC
                """
            ),
            params,
        ).fetchall()
    except Exception:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for row in rows:
        if not row or row[0] is None or isinstance(row[0], (bytes, bytearray)):
            continue
        raw_d = str(row[0]).strip()[:10]
        if len(raw_d) != 10 or raw_d[4] != "-" or raw_d[7] != "-":
            continue
        try:
            iso = date.fromisoformat(raw_d).isoformat()
        except (TypeError, ValueError, OverflowError):
            continue
        if iso not in seen:
            seen.add(iso)
            out.append(iso)
    out.sort()
    return out


def classify_holding_freshness(
    holding_date: date | datetime | str | None,
    ref_date: date | datetime | str | None,
    *,
    session_dates: list[str] | None = None,
    db: Session | None = None,
) -> tuple[int | None, str, bool]:
    """Classify ETF holding disclosure lag in trading sessions.

    Returns ``(lag_sessions, status, used_session_calendar)`` where ``status`` is
    ``"current"`` (0), ``"recent"`` (1..2), or ``"stale"`` (>2 or invalid date).
    """
    try:
        holding_iso = _normalize_as_of(holding_date)
    except (TypeError, ValueError, OverflowError):
        return (None, "stale", False)
    if holding_iso is None:
        return (None, "stale", False)
    try:
        ref_iso = _normalize_as_of(ref_date)
    except (TypeError, ValueError, OverflowError):
        return (None, "stale", False)
    if ref_iso is None:
        return (0, "current", False)
    if holding_iso >= ref_iso:
        return (0, "current", bool(session_dates))

    if session_dates is not None:
        is_strictly_ascending = all(
            session_dates[i] < session_dates[i + 1]
            for i in range(len(session_dates) - 1)
        )
        sessions = list(session_dates) if is_strictly_ascending else sorted(set(session_dates))
    elif db is not None:
        sessions = valid_kline_session_dates(db, up_to=ref_iso)
    else:
        sessions = []
    sessions_le_ref = sessions[: bisect_right(sessions, ref_iso)]
    cal_days = (date.fromisoformat(ref_iso) - date.fromisoformat(holding_iso)).days

    if not sessions_le_ref:
        lag = cal_days
        used_session_calendar = False
    elif sessions_le_ref[-1] == ref_iso:
        obs_lag = len(sessions_le_ref) - bisect_right(sessions_le_ref, holding_iso)
        if holding_iso < sessions_le_ref[0] and obs_lag <= 2:
            lag = max(obs_lag, cal_days)
            used_session_calendar = False
        else:
            lag = obs_lag
            used_session_calendar = True
    else:
        tail_gap_days = (date.fromisoformat(ref_iso) - date.fromisoformat(sessions_le_ref[-1])).days
        if tail_gap_days > 14:
            lag = cal_days
            used_session_calendar = False
        else:
            obs_lag = (len(sessions_le_ref) - bisect_right(sessions_le_ref, holding_iso)) + 1
            if holding_iso < sessions_le_ref[0] and obs_lag <= 2:
                lag = max(obs_lag, cal_days)
                used_session_calendar = False
            else:
                lag = obs_lag
                used_session_calendar = True

    status = "current" if lag <= 0 else ("recent" if lag <= 2 else "stale")
    return (lag, status, used_session_calendar)


def etf_recommendations(
    db: Session,
    *,
    strategy_decisions: dict[str, dict[str, Any]] | None = None,
    strategy_as_of: str | None = None,
    only_active: bool | None = None,
    limit: int | None = 200,
    as_of: date | str | None = None,
    group_map: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Rank tracked ETFs by current underlying trend, breadth and data quality.

    The holding-change value is intentionally not treated as investor fund flow:
    it describes the manager's portfolio adjustment and is shown separately.
    """
    as_of_iso = _normalize_as_of(as_of)
    holding_date_filter = "AND h2.date <= :as_of" if as_of_iso is not None else ""
    sql_params: dict[str, Any] = {"as_of": as_of_iso} if as_of_iso is not None else {}

    decisions = strategy_decisions or {}
    decision_views = {
        str(stock_id): (row.get("market_view") or {})
        for stock_id, row in decisions.items()
        if isinstance(row, dict)
    }
    usable_market_views = [
        view
        for view in decision_views.values()
        if _usable_market_view(view)
        and str(view.get("quality_status") or "usable") != "quarantined"
    ]
    if usable_market_views:
        n_views = len(usable_market_views)
        raw_ms = sum(_finite_float(view.get("score")) for view in usable_market_views) / n_views
        if not math.isfinite(raw_ms):
            raw_ms = sum(_finite_float(view.get("score")) / n_views for view in usable_market_views)
        market_score = raw_ms if math.isfinite(raw_ms) else 0.0
    else:
        market_score = 0.0
    market_bullish_ratio = (
        sum(1 for view in usable_market_views if view.get("stance") == "bullish")
        / len(usable_market_views)
        if usable_market_views
        else 0.0
    )
    if market_score >= 12:
        market_label = "偏多盤"
    elif market_score <= -12:
        market_label = "偏空盤"
    else:
        market_label = "震盪盤"

    scoped_ids = _scoped_etf_ids(db)
    if scoped_ids == []:
        return {
            "as_of": None,
            "strategy_as_of": strategy_as_of,
            "market_context": {"label": "資料不足", "score": None, "bullish_ratio_pct": None},
            "count": 0,
            "items": [],
            "methodology": "尚無 ETF 持股快照，無法建立盤面匹配排序。",
        }
    has_basic = True if scoped_ids is not None else _has_etf_basic_rows(db)
    basic_join = (
        "JOIN etf_basic b ON b.etf_id=h.etf_id"
        if has_basic
        else "LEFT JOIN etf_basic b ON b.etf_id=h.etf_id"
    )
    is_active_expr = "b.is_active" if has_basic else "COALESCE(b.is_active, 0)"
    name_expr = "b.name" if has_basic else "COALESCE(b.name, h.etf_id)"
    issuer_expr = "b.issuer" if has_basic else "COALESCE(b.issuer, '')"
    condition = ""
    if only_active is True:
        condition = f"AND {is_active_expr}=1"
    elif only_active is False:
        condition = f"AND {is_active_expr}=0"
    scoped_cond = "AND h.etf_id IN :scoped_ids" if scoped_ids is not None else ""
    holdings_stmt = text(
        f"""
        SELECT h.etf_id, {name_expr}, {issuer_expr}, {is_active_expr}, h.date,
               h.stock_id, h.stock_name, h.weight_pct
        FROM etf_holdings h
        {basic_join}
        WHERE h.date=(
            SELECT MAX(h2.date) FROM etf_holdings h2
            WHERE h2.etf_id=h.etf_id {holding_date_filter}
        ) {condition} {scoped_cond}
        ORDER BY h.etf_id, h.weight_pct DESC, h.stock_id
        """
    )
    if scoped_ids is not None:
        holdings_stmt = holdings_stmt.bindparams(bindparam("scoped_ids", expanding=True))
        sql_params["scoped_ids"] = scoped_ids
    holdings = db.execute(holdings_stmt, sql_params).fetchall()
    if not holdings:
        return {
            "as_of": None,
            "strategy_as_of": strategy_as_of,
            "market_context": {"label": "資料不足", "score": None, "bullish_ratio_pct": None},
            "count": 0,
            "items": [],
            "methodology": "尚無 ETF 持股快照，無法建立盤面匹配排序。",
        }

    session_dates = valid_kline_session_dates(db, up_to=as_of_iso)
    market_as_of: str | None = session_dates[-1] if session_dates else None
    returns_recency_floor: str | None = None
    if market_as_of is not None and session_dates:
        session_floor = session_dates[max(0, len(session_dates) - 6)]
        calendar_floor = (date.fromisoformat(market_as_of) - timedelta(days=21)).isoformat()
        returns_recency_floor = max(session_floor, calendar_floor)

    ohlcv_plain = _kline_valid_ohlcv_sql(db)
    ohlcv_k = _kline_valid_ohlcv_sql(db, "k")
    momentum_as_of = market_as_of if market_as_of is not None else as_of_iso
    momentum_date_filter = "AND k.date <= :momentum_as_of" if momentum_as_of is not None else ""
    momentum_params = dict(sql_params)
    if momentum_as_of is not None:
        momentum_params["momentum_as_of"] = momentum_as_of
    corrupt_market_day_sids: set[str] = set()
    if market_as_of is not None:
        bad_rows = db.execute(
            text(
                f"SELECT DISTINCT stock_id FROM kline_technical "
                f"WHERE date = :d AND NOT ({ohlcv_plain})"
            ),
            {"d": market_as_of},
        ).fetchall()
        corrupt_market_day_sids = {str(r[0]) for r in bad_rows if r and r[0] is not None}

    momentum_stmt = text(
        f"""
        WITH held AS (
          SELECT DISTINCT h.stock_id
          FROM etf_holdings h
          {basic_join}
          WHERE h.date=(
            SELECT MAX(h2.date) FROM etf_holdings h2
            WHERE h2.etf_id=h.etf_id {holding_date_filter}
          ) {condition} {scoped_cond}
        ), ranked AS (
          SELECT k.stock_id, k.date, k.close,
                 ROW_NUMBER() OVER (PARTITION BY k.stock_id ORDER BY k.date DESC) AS rn
          FROM kline_technical k
          JOIN held ON held.stock_id=k.stock_id
          WHERE {ohlcv_k}
            {momentum_date_filter}
        )
        SELECT stock_id,
               MAX(CASE WHEN rn=1 THEN date END) AS latest_date,
               MAX(CASE WHEN rn=1 THEN close END) AS latest_close,
               MAX(CASE WHEN rn=21 THEN close END) AS close_20_sessions_ago
        FROM ranked
        WHERE rn IN (1, 21)
        GROUP BY stock_id
        """
    )
    if scoped_ids is not None:
        momentum_stmt = momentum_stmt.bindparams(bindparam("scoped_ids", expanding=True))
    momentum_rows = db.execute(momentum_stmt, momentum_params).fetchall()
    returns_20d: dict[str, float] = {}
    for stock_id, latest_bar_date, latest_close, old_close in momentum_rows:
        if latest_close is None or old_close is None or str(stock_id) in corrupt_market_day_sids:
            continue
        if returns_recency_floor is not None:
            bar_iso = str(latest_bar_date or "").strip()[:10]
            if not bar_iso or bar_iso < returns_recency_floor:
                continue
        try:
            lc = float(latest_close)
            oc = float(old_close)
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(lc) and math.isfinite(oc) and lc > 0.0 and oc > 0.0):
            continue
        ret = (lc / oc - 1.0) * 100.0
        if math.isfinite(ret):
            returns_20d[str(stock_id)] = ret

    precise_groups: dict[str, str] = {}
    if group_map is not None:
        precise_groups = {
            str(stock_id): str(group_name or "").strip()
            for stock_id, group_name in group_map.items()
            if group_name
        }
    else:
        try:
            precise_groups = {
                str(stock_id): str(group_name or "").strip()
                for stock_id, group_name in db.execute(
                    text("SELECT stock_id, precise_group FROM stock_theme_cache")
                ).fetchall()
                if group_name
            }
        except Exception:
            # Recommendation ranking still works when a tiny fixture has no theme cache.
            precise_groups = {}

    by_etf: dict[str, dict[str, Any]] = {}
    for etf_id, name, issuer, is_active, holding_date, stock_id, stock_name, weight_pct in holdings:
        bucket = by_etf.setdefault(
            str(etf_id),
            {
                "etf_id": str(etf_id),
                "name": str(name or ""),
                "issuer": str(issuer or ""),
                "is_active": bool(is_active),
                "as_of": str(holding_date)[:10],
                "holdings": [],
            },
        )
        bucket["holdings"].append(
            {
                "stock_id": str(stock_id),
                "stock_name": str(stock_name or ""),
                "weight_pct": max(0.0, _finite_float(weight_pct)),
            }
        )

    recommendation_items: list[dict[str, Any]] = []
    for bucket in by_etf.values():
        rows = bucket.pop("holdings")
        rows.sort(key=lambda row: (-row["weight_pct"], row["stock_id"]))
        max_w = max((row["weight_pct"] for row in rows), default=0.0)
        has_weights = math.isfinite(max_w) and max_w > 0.0
        w_scale = max_w if (has_weights and max_w > 1e100) else 1.0
        scaled_weights = [
            ((row["weight_pct"] / w_scale) if has_weights else 1.0)
            for row in rows
        ]
        total_weight = sum(scaled_weights)
        if not math.isfinite(total_weight) or total_weight <= 0.0:
            total_weight = float(len(rows) or 1)
            scaled_weights = [1.0] * len(rows)
        decision_weight = 0.0
        decision_pairs: list[tuple[float, float]] = []
        bullish_weight = 0.0
        momentum_weight = 0.0
        momentum_pairs: list[tuple[float, float]] = []
        weighted_groups: dict[str, float] = {}
        for row, weight in zip(rows, scaled_weights):
            stock_id = row["stock_id"]
            view = decision_views.get(stock_id)
            if _usable_market_view(view) and str(
                view.get("quality_status") or "usable"
            ) != "quarantined":
                decision_weight += weight
                decision_pairs.append((weight, _finite_float(view.get("score"))))
                if view.get("stance") == "bullish":
                    bullish_weight += weight
            if stock_id in returns_20d:
                ret_20 = _finite_float(returns_20d[stock_id])
                momentum_weight += weight
                momentum_pairs.append((weight, ret_20))
            group = precise_groups.get(stock_id)
            if group:
                weighted_groups[group] = weighted_groups.get(group, 0.0) + weight

        coverage_ratio = decision_weight / total_weight if total_weight > 0 else 0.0
        view_available = False
        weighted_view_score: float | None = None
        bullish_weight_pct: float | None = None
        if decision_weight > 0:
            raw_ws = sum(w * s for w, s in decision_pairs) / decision_weight
            if not math.isfinite(raw_ws):
                raw_ws = sum((w / decision_weight) * s for w, s in decision_pairs)
            if math.isfinite(raw_ws):
                weighted_view_score = raw_ws
                view_available = True
            raw_bw = bullish_weight / decision_weight * 100.0
            if math.isfinite(raw_bw):
                bullish_weight_pct = raw_bw
        breadth_available = bool(decision_weight > 0 and bullish_weight_pct is not None)

        momentum_coverage = momentum_weight / total_weight if total_weight > 0 else 0.0
        momentum_available = False
        weighted_return: float | None = None
        if momentum_weight > 0:
            raw_wr = sum(w * r for w, r in momentum_pairs) / momentum_weight
            if not math.isfinite(raw_wr):
                raw_wr = sum((w / momentum_weight) * r for w, r in momentum_pairs)
            if math.isfinite(raw_wr):
                weighted_return = raw_wr
                momentum_available = True

        raw_top_ten = sum(row["weight_pct"] for row in rows[:10])
        if math.isfinite(raw_top_ten):
            top_ten_weight = raw_top_ten
        else:
            top_ten_weight = (
                sum(scaled_weights[:10]) / total_weight * 100.0
                if total_weight > 0
                else 0.0
            )
        if not math.isfinite(coverage_ratio):
            coverage_ratio = 0.0
        if not math.isfinite(momentum_coverage):
            momentum_coverage = 0.0
        if not math.isfinite(top_ten_weight):
            top_ten_weight = 0.0
        diversification_available = bool(has_weights)

        view_component = (
            _clamp(50.0 + weighted_view_score * 0.5)
            if view_available and weighted_view_score is not None
            else 50.0
        )
        momentum_component = (
            _clamp(50.0 + weighted_return * 3.0)
            if momentum_available and weighted_return is not None
            else 50.0
        )
        breadth_component = (
            _clamp(bullish_weight_pct)
            if breadth_available and bullish_weight_pct is not None
            else 0.0
        )
        diversification_component = _clamp(
            100.0 - max(0.0, top_ten_weight - 55.0) * 1.5, 35.0, 100.0
        )
        ref_date_str = market_as_of or as_of_iso
        lag_sessions, freshness, used_session_calendar = classify_holding_freshness(
            bucket["as_of"],
            ref_date_str,
            session_dates=session_dates,
        )
        freshness_component = (
            100.0 if freshness == "current" else 72.0 if freshness == "recent" else 25.0
        )
        bearish_penalty = 4.0 if market_score <= -12 else 0.0
        score = (
            view_component * 0.35
            + momentum_component * 0.25
            + breadth_component * 0.15
            + diversification_component * 0.15
            + freshness_component * 0.10
            - bearish_penalty
        )
        score = round(_clamp(score), 1)
        score_breakdown = {
            "view": {
                "score": round(view_component, 1),
                "weight": 0.35,
                "raw": round(weighted_view_score, 1)
                if view_available and weighted_view_score is not None
                else None,
                "available": view_available,
            },
            "momentum": {
                "score": round(momentum_component, 1),
                "weight": 0.25,
                "raw": round(weighted_return, 2)
                if momentum_available and weighted_return is not None
                else None,
                "available": momentum_available,
            },
            "breadth": {
                "score": round(breadth_component, 1),
                "weight": 0.15,
                "raw": round(bullish_weight_pct, 1)
                if breadth_available and bullish_weight_pct is not None
                else None,
                "available": breadth_available,
            },
            "diversification": {
                "score": round(diversification_component, 1),
                "weight": 0.15,
                "raw": round(top_ten_weight, 1) if diversification_available else None,
                "available": diversification_available,
            },
            "freshness": {
                "score": round(freshness_component, 1),
                "weight": 0.10,
                "lag_sessions": lag_sessions,
                "status": freshness,
                "available": bool(ref_date_str is not None and lag_sessions is not None),
            },
            "bearish_penalty": bearish_penalty,
            "total": score,
        }
        confidence = (
            "high"
            if coverage_ratio >= 0.8 and momentum_coverage >= 0.8 and freshness == "current"
            else "medium"
            if coverage_ratio >= 0.55 and momentum_coverage >= 0.55 and freshness != "stale"
            else "low"
        )
        theme = _etf_theme(bucket["name"], weighted_groups, is_active=bucket["is_active"])
        reasons = [
            (
                f"成分股偏多權重 {bullish_weight_pct:.0f}%"
                if bullish_weight_pct is not None
                else "策略覆蓋不足，暫不計偏多權重"
            ),
            (
                f"成分股近 20 個交易日加權報酬 {weighted_return:+.1f}%"
                if weighted_return is not None
                else "近 20 日價格覆蓋不足，暫不計動能報酬"
            ),
            (
                f"前十大持股集中度 {top_ten_weight:.1f}%"
                if has_weights
                else "持股權重待補，暫採等權重估算"
            ),
        ]
        risk_flags: list[str] = []
        if freshness != "current":
            if lag_sessions is not None:
                unit = "個交易日" if used_session_calendar else "日"
                risk_flags.append(f"持股揭露落後盤面 {max(lag_sessions, 1)} {unit}")
            else:
                risk_flags.append("持股揭露落後盤面（日期異常）")
        if coverage_ratio < 0.55:
            risk_flags.append("策略覆蓋不足")
        if has_weights and top_ten_weight > 75:
            risk_flags.append("持股集中度偏高")
        if weighted_return is not None and weighted_return < 0:
            risk_flags.append("近 20 日動能為負")
        recommendation_items.append(
            {
                **bucket,
                "theme": theme,
                "score": score,
                "score_breakdown": score_breakdown,
                "action": _recommendation_action(score, coverage_ratio, freshness),
                "confidence": confidence,
                "freshness": freshness,
                "holding_lag_sessions": lag_sessions,
                "holding_count": len(rows),
                "strategy_coverage_pct": round(coverage_ratio * 100.0, 1),
                "momentum_coverage_pct": round(momentum_coverage * 100.0, 1),
                "bullish_weight_pct": round(bullish_weight_pct, 1)
                if bullish_weight_pct is not None
                else None,
                "weighted_view_score": round(weighted_view_score, 1)
                if weighted_view_score is not None
                else None,
                "weighted_return_20d_pct": round(weighted_return, 2)
                if weighted_return is not None
                else None,
                "top10_weight_pct": round(top_ten_weight, 1),
                "top_holdings": rows[:5],
                "reasons": reasons,
                "risk_flags": risk_flags,
            }
        )

    recommendation_items.sort(key=lambda row: (-row["score"], row["etf_id"]))
    for rank, row in enumerate(recommendation_items, start=1):
        row["rank"] = rank
    if limit is not None and limit > 0:
        recommendation_items = recommendation_items[:limit]
    effective_as_of = market_as_of or as_of_iso
    return {
        "as_of": effective_as_of,
        "strategy_as_of": strategy_as_of or effective_as_of,
        "holdings_latest_date": max(bucket["as_of"] for bucket in by_etf.values()),
        "market_context": {
            "label": market_label,
            "score": round(market_score, 1),
            "bullish_ratio_pct": round(market_bullish_ratio * 100.0, 1),
            "decision_count": len(usable_market_views),
        },
        "count": len(recommendation_items),
        "items": recommendation_items,
        "methodology": (
            "盤面匹配分數＝成分股多空觀點 35%＋20 日動能 25%＋偏多廣度 15%＋"
            "分散度 15%＋資料新鮮度 10%；ETF 持股加減碼是經理人調整，不等同投資人申購資金流。"
        ),
        "disclaimer": "排序用於盤面比較與優先研究，不是保證報酬或個人化投資建議。",
    }


def stock_flow_ranking(
    db: Session,
    days: int = 1,
    only_active: bool = True,
    limit: int = 50,
    as_of: date | str | None = None,
) -> dict[str, Any]:
    """
    跨 ETF 個股買賣超排行：近 N 個快照日內所有 ETF 對每檔個股的增減股數估值合計。
    """
    as_of_iso = _normalize_as_of(as_of)
    scoped_ids = _scoped_etf_ids(db)
    if scoped_ids == []:
        return {"as_of": None, "buys": [], "sells": [], "message": "尚無 ETF 持股資料"}
    has_basic = True if scoped_ids is not None else _has_etf_basic_rows(db)
    basic_join = (
        "JOIN etf_basic b ON b.etf_id = h.etf_id"
        if has_basic
        else "LEFT JOIN etf_basic b ON b.etf_id = h.etf_id"
    )
    is_active_expr = "b.is_active" if has_basic else "COALESCE(b.is_active, 0)"
    cond = f"AND {is_active_expr}=1" if only_active else ""
    scoped_cond = "AND h.etf_id IN :scoped_ids" if scoped_ids is not None else ""
    as_of_cond = "AND h.date <= :as_of" if as_of_iso is not None else ""
    date_params: dict[str, Any] = {"n": days + 1}
    if as_of_iso is not None:
        date_params["as_of"] = as_of_iso
    dates_stmt = text(
        f"""
        SELECT DISTINCT h.date
        FROM etf_holdings h
        {basic_join}
        WHERE 1=1 {cond} {scoped_cond} {as_of_cond}
        ORDER BY h.date DESC
        LIMIT :n
        """
    )
    if scoped_ids is not None:
        dates_stmt = dates_stmt.bindparams(bindparam("scoped_ids", expanding=True))
        date_params["scoped_ids"] = scoped_ids
    dates = db.execute(dates_stmt, date_params).fetchall()
    dlist = sorted(str(r[0]) for r in dates if r and r[0])
    if not dlist:
        return {"as_of": None, "buys": [], "sells": [], "message": "尚無 ETF 持股資料"}
    if len(dlist) < 2:
        return {"as_of": dlist[-1], "buys": [], "sells": [], "message": "快照不足兩日，尚無法計算進出"}
    start_d, end_d = dlist[0], dlist[-1]

    rows_params: dict[str, Any] = {"sd": start_d, "ed": end_d}
    rows_stmt = text(
        f"""
        SELECT h.etf_id, h.stock_id, h.stock_name, h.date, h.shares
        FROM etf_holdings h
        {basic_join}
        WHERE h.date >= :sd AND h.date <= :ed {cond} {scoped_cond}
        ORDER BY h.etf_id, h.stock_id, h.date
        """
    )
    if scoped_ids is not None:
        rows_stmt = rows_stmt.bindparams(bindparam("scoped_ids", expanding=True))
        rows_params["scoped_ids"] = scoped_ids
    rows = db.execute(rows_stmt, rows_params).fetchall()
    closes = _close_price_map(db, end_d)

    # 每檔 (etf, stock) 取期間首末快照的股數差
    series: dict[tuple[str, str], list[tuple[str, float]]] = {}
    names: dict[str, str] = {}
    etf_dates: dict[str, set[str]] = {}
    for eid, sid, sname, d, shares in rows:
        key = (str(eid), str(sid))
        series.setdefault(key, []).append((str(d), _finite_float(shares)))
        names[str(sid)] = sname or names.get(str(sid), "")
        etf_dates.setdefault(str(eid), set()).add(str(d))

    # 只納入期間內至少有 2 個快照日的 ETF，避免首日 baseline 全倉被誤算為買超
    comparable_etfs = {eid for eid, ds in etf_dates.items() if len(ds) >= 2}

    agg: dict[str, dict[str, Any]] = {}
    for (eid, sid), pts in series.items():
        if eid not in comparable_etfs:
            continue
        pts.sort()
        etf_first_d = min(etf_dates[eid])
        etf_last_d = max(etf_dates[eid])
        first_sh = pts[0][1] if pts[0][0] == etf_first_d else 0.0
        # 若該 ETF 在起始日尚無此持股（新建倉），first=0
        last_sh = pts[-1][1] if pts[-1][0] == etf_last_d else 0.0
        chg = last_sh - first_sh
        if not math.isfinite(chg) or chg == 0:
            continue
        price = closes.get(sid)
        val_raw = chg * price if price is not None else None
        val = val_raw if (val_raw is not None and math.isfinite(val_raw)) else None
        a = agg.setdefault(
            sid,
            {
                "stock_id": sid,
                "stock_name": names.get(sid, ""),
                "total_change_shares": None,
                "total_value": None,
                "has_price": False,
                "etf_count": 0,
                "etfs": [],
                "_share_changes": [],
                "_value_changes": [],
                "_value_valid": price is not None,
            },
        )
        a["_share_changes"].append(chg)
        if val is not None and a["_value_valid"]:
            a["_value_changes"].append(val)
        else:
            a["_value_valid"] = False
        a["etf_count"] += 1
        a["etfs"].append(
            {
                "etf_id": eid,
                "change_shares": chg,
                "value": round(val) if val is not None else None,
            }
        )

    ranked: list[dict[str, Any]] = []
    for a in agg.values():
        share_changes = a.pop("_share_changes")
        value_changes = a.pop("_value_changes")
        value_valid = bool(a.pop("_value_valid", False))
        a["total_change_shares"] = _exact_finite_sum(share_changes)

        if value_valid and value_changes:
            total_val = _exact_finite_sum(value_changes)
            if total_val is not None:
                a["total_value"] = round(total_val)
                a["has_price"] = True
            else:
                a["total_value"] = None
                a["has_price"] = False
        else:
            a["total_value"] = None
            a["has_price"] = False
        a["etfs"].sort(
            key=lambda x: (
                x["value"] is None,
                -abs(x["value"] or 0),
                -abs(_finite_float(x.get("change_shares"), 0.0)),
                x["etf_id"],
            )
        )
        ranked.append(a)

    buys = sorted(
        [
            a
            for a in ranked
            if (a["total_value"] is not None and a["total_value"] > 0)
            or (
                a["total_value"] is None
                and a["total_change_shares"] is not None
                and a["total_change_shares"] > 0
            )
        ],
        key=lambda x: (
            x["total_value"] is None,
            -(x["total_value"] or 0),
            -(x["total_change_shares"] or 0.0),
            x["stock_id"],
        ),
    )[:limit]
    sells = sorted(
        [
            a
            for a in ranked
            if (a["total_value"] is not None and a["total_value"] < 0)
            or (
                a["total_value"] is None
                and a["total_change_shares"] is not None
                and a["total_change_shares"] < 0
            )
        ],
        key=lambda x: (
            x["total_value"] is None,
            x["total_value"] or 0,
            x["total_change_shares"] or 0.0,
            x["stock_id"],
        ),
    )[:limit]
    return {"as_of": end_d, "start_date": start_d, "days": days, "buys": buys, "sells": sells}


ETF_TREND_WINDOWS: tuple[int, ...] = (1, 5, 10, 20)
ETF_TREND_MAX_HISTORY_DATES: int = 30
ETF_TREND_QUERY_DEPTH: int = ETF_TREND_MAX_HISTORY_DATES + 1


def _clean_zero(value: float) -> float:
    return 0.0 if value == 0.0 else value


def _clean_nonneg_float(value: Any) -> float | None:
    parsed = _optional_finite_float(value)
    if parsed is None or parsed < 0.0:
        return None
    return _clean_zero(parsed)


def _safe_round(value: float | None, ndigits: int = 2) -> float | None:
    if value is None or not math.isfinite(value):
        return None
    rounded = round(value, ndigits)
    if not math.isfinite(rounded):
        return None
    return _clean_zero(rounded)


def _safe_round_int(value: float | None) -> int | None:
    if value is None or not math.isfinite(value):
        return None
    return int(round(value))


def _safe_sum(values: list[float]) -> float | None:
    total = 0.0
    for val in values:
        if not math.isfinite(val):
            return None
        total += val
        if not math.isfinite(total):
            return None
    return _clean_zero(total)


def _empty_trend_window(days: int) -> dict[str, Any]:
    return {
        "days": int(days),
        "start_date": None,
        "end_date": None,
        "comparable_etf_count": 0,
        "net_change_shares": 0,
        "active_net_change_shares": 0,
        "passive_net_change_shares": 0,
        "buying_etf_count": 0,
        "selling_etf_count": 0,
        "new_entry_count": 0,
        "exited_etf_count": 0,
        "signal": "none",
        "exits": [],
    }


def empty_etf_trend_payload() -> dict[str, Any]:
    """Canonical empty multi-period ETF exposure trend contract."""
    return {
        "available_sessions": 0,
        "first_date": None,
        "last_date": None,
        "default_window": "1d",
        "direction": "none",
        "history": [],
        "windows": {f"{k}d": _empty_trend_window(k) for k in ETF_TREND_WINDOWS},
        "by_etf": {},
    }


def _classify_window_signal(
    buying_count: int,
    selling_count: int,
    net_change_fin: float | None,
) -> str:
    if (
        buying_count > 0
        and net_change_fin is not None
        and net_change_fin > 0
        and buying_count >= selling_count
    ):
        return "net_inflow"
    if (
        selling_count > 0
        and net_change_fin is not None
        and net_change_fin < 0
        and selling_count >= buying_count
    ):
        return "net_outflow"
    return "mixed"


def _synthesize_single_step_trend(
    sorted_items: list[dict[str, Any]],
    sorted_exits: list[dict[str, Any]],
    net_change_shares: int | None,
    buying_etf_count: int,
    selling_etf_count: int,
    signal: str,
) -> dict[str, Any]:
    """Fallback single-step trend when build_stock_etf_exposure is called without multi-day history."""
    trend = empty_etf_trend_payload()
    if not sorted_items and not sorted_exits:
        return trend

    has_activity = bool(sorted_items or sorted_exits)
    comparable_items = [
        row for row in sorted_items if _optional_finite_float(row.get("change_shares")) is not None
    ]
    comparable_exits = [
        row for row in sorted_exits if _optional_finite_float(row.get("change_shares")) is not None
    ]
    comparable_all = comparable_items + comparable_exits
    active_diffs = [
        _finite_float(row.get("change_shares"), 0.0)
        for row in comparable_all
        if bool(row.get("is_active"))
    ]
    passive_diffs = [
        _finite_float(row.get("change_shares"), 0.0)
        for row in comparable_all
        if not bool(row.get("is_active"))
    ]
    end_dates = [
        str(row.get("as_of"))
        for row in comparable_items
        if row.get("as_of")
    ] + [
        str(row.get("cur_date"))
        for row in comparable_exits
        if row.get("cur_date")
    ]
    start_dates = [
        str(row.get("prev_date"))
        for row in comparable_exits
        if row.get("prev_date")
    ]
    window_exits = [
        {
            "etf_id": str(row.get("etf_id") or ""),
            "etf_name": row.get("etf_name"),
            "is_active": bool(row.get("is_active")),
            "prev_date": row.get("prev_date"),
            "cur_date": row.get("cur_date"),
            "last_held_date": row.get("prev_date"),
            "prev_weight_pct": _optional_finite_float(row.get("prev_weight_pct")),
            "prev_shares": _optional_finite_float(row.get("prev_shares")),
            "change_shares": _optional_finite_float(row.get("change_shares")),
            "change_weight_pct": _optional_finite_float(row.get("change_weight_pct")),
        }
        for row in sorted_exits
    ]
    w1 = {
        "days": 1,
        "start_date": min(start_dates) if start_dates else None,
        "end_date": max(end_dates) if end_dates else None,
        "comparable_etf_count": len(comparable_all),
        "net_change_shares": net_change_shares,
        "active_net_change_shares": (
            None
            if not comparable_all
            else (_safe_round_int(_safe_sum(active_diffs)) if active_diffs else 0)
        ),
        "passive_net_change_shares": (
            None
            if not comparable_all
            else (_safe_round_int(_safe_sum(passive_diffs)) if passive_diffs else 0)
        ),
        "buying_etf_count": buying_etf_count,
        "selling_etf_count": selling_etf_count,
        "new_entry_count": 0,
        "exited_etf_count": len(window_exits),
        "signal": signal,
        "exits": window_exits,
    }
    trend["windows"]["1d"] = w1
    for k in ETF_TREND_WINDOWS:
        if k == 1:
            continue
        if has_activity:
            wk = _empty_trend_window(k)
            wk["signal"] = "insufficient_history"
            wk["net_change_shares"] = None
            wk["active_net_change_shares"] = None
            wk["passive_net_change_shares"] = None
            trend["windows"][f"{k}d"] = wk

    by_etf: dict[str, dict[str, Any]] = {}
    for row in sorted_items:
        eid = str(row.get("etf_id") or "")
        if not eid:
            continue
        ch1 = _optional_finite_float(row.get("change_shares"))
        if ch1 is not None:
            ch1 = _clean_zero(ch1)
        if ch1 is None:
            st1 = "insufficient_history"
        elif ch1 > 0.0:
            st1 = "added"
        elif ch1 < 0.0:
            st1 = "reduced"
        else:
            st1 = "unchanged"
        by_etf[eid] = {
            "change_1d": ch1,
            "change_5d": None,
            "change_10d": None,
            "change_20d": None,
            "weight_change_1d": None,
            "weight_change_5d": None,
            "weight_change_10d": None,
            "weight_change_20d": None,
            "status_1d": st1,
            "status_5d": "insufficient_history",
            "status_10d": "insufficient_history",
            "status_20d": "insufficient_history",
            "streak_days": 1 if (ch1 is not None and ch1 > 0.0) else (-1 if (ch1 is not None and ch1 < 0.0) else 0),
            "buy_days_20d": 1 if (ch1 is not None and ch1 > 0.0) else 0,
            "sell_days_20d": 1 if (ch1 is not None and ch1 < 0.0) else 0,
            "comparable_days_20d": 1 if ch1 is not None else 0,
            "snapshots_count": 2 if ch1 is not None else 1,
        }
    trend["by_etf"] = by_etf
    if signal == "net_inflow":
        trend["direction"] = "accumulating"
    elif signal == "net_outflow":
        trend["direction"] = "distributing"
    elif signal == "insufficient_history":
        trend["direction"] = "insufficient_history"
    elif buying_etf_count == 0 and selling_etf_count == 0:
        trend["direction"] = "flat"
    else:
        trend["direction"] = "mixed"
    return trend


def load_etf_exposure_history_snapshot(
    db: Session,
    *,
    stock_id: str | None = None,
    as_of: date | str | None = None,
    max_depth: int = ETF_TREND_QUERY_DEPTH,
) -> tuple[
    dict[str, list[str]],
    dict[str, dict[str, Any]],
    dict[str, dict[str, dict[str, tuple[Any, Any]]]],
]:
    """Load recent scoped ETF disclosure timelines and holdings in two bounded SQL CTE queries.

    Shared identically by live `stock_etf_exposure()` (`stock_id` set) and bulk
    `preload_etf_exposure_by_stock()` (`stock_id=None`) so both paths guarantee
    exact 1-to-1 parity across all normal, exited, stale, PIT, and corrupt rows.
    """
    scoped_ids = _scoped_etf_ids(db)
    if scoped_ids == []:
        return {}, {}, {}

    as_of_iso = _normalize_as_of(as_of)
    where_clauses: list[str] = []
    params: dict[str, Any] = {"max_depth": max(2, int(max_depth))}
    if as_of_iso is not None:
        where_clauses.append("date <= :as_of")
        params["as_of"] = as_of_iso
    if scoped_ids is not None:
        where_clauses.append("etf_id IN :scoped_ids")
        params["scoped_ids"] = scoped_ids
    date_where = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

    dates_stmt = text(
        f"""
        WITH etf_dates AS (
          SELECT d.etf_id, d.date,
                 ROW_NUMBER() OVER (PARTITION BY d.etf_id ORDER BY d.date DESC) AS rn
          FROM (SELECT DISTINCT etf_id, date FROM etf_holdings {date_where}) d
          JOIN etf_basic b ON b.etf_id = d.etf_id
        )
        SELECT ed.etf_id, b.name, b.is_active, ed.date
        FROM etf_dates ed
        JOIN etf_basic b ON b.etf_id = ed.etf_id
        WHERE ed.rn <= :max_depth
        ORDER BY ed.etf_id, ed.rn
        """
    )
    if scoped_ids is not None:
        dates_stmt = dates_stmt.bindparams(bindparam("scoped_ids", expanding=True))
    date_rows = db.execute(dates_stmt, params).fetchall()
    if not date_rows:
        return {}, {}, {}

    etf_dates_desc: dict[str, list[str]] = {}
    etf_meta: dict[str, dict[str, Any]] = {}
    for eid_raw, name, is_active, d_raw in date_rows:
        eid = str(eid_raw)
        etf_dates_desc.setdefault(eid, []).append(str(d_raw))
        if eid not in etf_meta:
            etf_meta[eid] = {
                "etf_id": eid,
                "etf_name": name,
                "is_active": bool(is_active),
            }

    stock_filter = "AND h.stock_id = :sid" if stock_id is not None else ""
    hold_params = dict(params)
    if stock_id is not None:
        hold_params["sid"] = str(stock_id)

    hold_stmt = text(
        f"""
        WITH etf_dates AS (
          SELECT d.etf_id, d.date,
                 ROW_NUMBER() OVER (PARTITION BY d.etf_id ORDER BY d.date DESC) AS rn
          FROM (SELECT DISTINCT etf_id, date FROM etf_holdings {date_where}) d
          JOIN etf_basic b ON b.etf_id = d.etf_id
        )
        SELECT h.stock_id, h.etf_id, h.date, h.weight_pct, h.shares
        FROM etf_dates ed
        JOIN etf_holdings h
          ON h.etf_id = ed.etf_id AND h.date = ed.date {stock_filter}
        WHERE ed.rn <= :max_depth
        """
    )
    if scoped_ids is not None:
        hold_stmt = hold_stmt.bindparams(bindparam("scoped_ids", expanding=True))
    hold_rows = db.execute(hold_stmt, hold_params).fetchall()

    rows_by_stock: dict[str, dict[str, dict[str, tuple[Any, Any]]]] = {}
    for sid_raw, eid_raw, d_raw, wt_raw, sh_raw in hold_rows:
        if sid_raw is None:
            continue
        sid_s = str(sid_raw)
        eid = str(eid_raw)
        if eid not in etf_meta:
            continue
        rows_by_stock.setdefault(sid_s, {}).setdefault(eid, {})[str(d_raw)] = (wt_raw, sh_raw)
    return etf_dates_desc, etf_meta, rows_by_stock


def _compute_stock_etf_trend(
    etf_dates_desc: dict[str, list[str]],
    etf_meta: dict[str, dict[str, Any]],
    stock_rows_by_etf_date: dict[str, dict[str, tuple[Any, Any]]],
    current_etf_ids: set[str],
) -> dict[str, Any]:
    """Compute multi-period ETF accumulation/distribution trend from bounded per-ETF snapshots."""
    relevant_etfs = sorted(
        eid for eid in stock_rows_by_etf_date if etf_dates_desc.get(eid) and eid in etf_meta
    )
    if not relevant_etfs:
        return empty_etf_trend_payload()

    by_etf: dict[str, dict[str, Any]] = {}
    for eid in sorted(current_etf_ids):
        dates = etf_dates_desc.get(eid) or []
        by_etf[eid] = {
            "change_1d": None,
            "change_5d": None,
            "change_10d": None,
            "change_20d": None,
            "weight_change_1d": None,
            "weight_change_5d": None,
            "weight_change_10d": None,
            "weight_change_20d": None,
            "status_1d": "insufficient_history",
            "status_5d": "insufficient_history",
            "status_10d": "insufficient_history",
            "status_20d": "insufficient_history",
            "streak_days": 0,
            "buy_days_20d": 0,
            "sell_days_20d": 0,
            "comparable_days_20d": 0,
            "snapshots_count": min(len(dates), ETF_TREND_MAX_HISTORY_DATES),
        }

    # 1) Multi-period windows (1d / 5d / 10d / 20d) & per-ETF multi-period deltas
    windows: dict[str, dict[str, Any]] = {}
    for k in ETF_TREND_WINDOWS:
        win_key = f"{k}d"
        all_diffs: list[float] = []
        active_diffs: list[float] = []
        passive_diffs: list[float] = []
        base_dates: list[str] = []
        cur_dates: list[str] = []
        buying_count = 0
        selling_count = 0
        new_entry_count = 0
        window_exits: list[dict[str, Any]] = []

        for eid in relevant_etfs:
            dates = etf_dates_desc[eid]
            meta = etf_meta[eid]
            etf_map = stock_rows_by_etf_date[eid]
            cur_d = dates[0]
            held_cur = cur_d in etf_map
            if len(dates) <= k:
                continue
            base_d = dates[k]
            held_base = base_d in etf_map

            if held_cur:
                cur_wt_raw, cur_sh_raw = etf_map[cur_d]
                cur_sh = _finite_float(cur_sh_raw, 0.0)
                cur_wt = _optional_finite_float(cur_wt_raw)
                if held_base:
                    base_wt_raw, base_sh_raw = etf_map[base_d]
                    base_sh = _finite_float(base_sh_raw, 0.0)
                    base_wt = _optional_finite_float(base_wt_raw)
                    raw_diff = cur_sh - base_sh
                    diff_sh: float | None = (
                        _clean_zero(raw_diff) if math.isfinite(raw_diff) else None
                    )
                    diff_wt = (
                        _safe_round(cur_wt - base_wt, 2)
                        if (cur_wt is not None and base_wt is not None)
                        else None
                    )
                    if diff_sh is None:
                        status = "insufficient_history"
                    elif diff_sh > 0.0:
                        status = "added"
                    elif diff_sh < 0.0:
                        status = "reduced"
                    else:
                        status = "unchanged"
                else:
                    diff_sh = _clean_zero(cur_sh) if math.isfinite(cur_sh) else None
                    diff_wt = _safe_round(cur_wt, 2)
                    if diff_sh is None:
                        status = "insufficient_history"
                    elif diff_sh > 0.0:
                        status = "new_entry"
                    elif diff_sh < 0.0:
                        status = "reduced"
                    else:
                        status = "unchanged"

                if eid in by_etf:
                    by_etf[eid][f"change_{win_key}"] = diff_sh
                    by_etf[eid][f"weight_change_{win_key}"] = diff_wt
                    by_etf[eid][f"status_{win_key}"] = status

                if diff_sh is not None:
                    all_diffs.append(diff_sh)
                    if meta["is_active"]:
                        active_diffs.append(diff_sh)
                    else:
                        passive_diffs.append(diff_sh)
                    base_dates.append(base_d)
                    cur_dates.append(cur_d)
                    if diff_sh > 0.0:
                        buying_count += 1
                        if status == "new_entry":
                            new_entry_count += 1
                    elif diff_sh < 0.0:
                        selling_count += 1
            elif held_base and base_d < cur_d:
                last_held_idx = k
                for idx in range(1, k + 1):
                    if dates[idx] in etf_map:
                        last_held_idx = idx
                        break
                last_held_date = dates[last_held_idx]
                exit_date = dates[last_held_idx - 1]
                base_wt_raw, base_sh_raw = etf_map[base_d]
                prev_wt_clean = _clean_nonneg_float(base_wt_raw)
                prev_sh_clean = _clean_nonneg_float(base_sh_raw)
                change_sh: float | None = (
                    _clean_zero(-prev_sh_clean)
                    if prev_sh_clean is not None and math.isfinite(-prev_sh_clean)
                    else None
                )
                change_wt: float | None = (
                    _clean_zero(-prev_wt_clean)
                    if prev_wt_clean is not None and math.isfinite(-prev_wt_clean)
                    else None
                )
                window_exits.append(
                    {
                        "etf_id": eid,
                        "etf_name": meta["etf_name"],
                        "is_active": meta["is_active"],
                        "prev_date": base_d,
                        "cur_date": exit_date,
                        "last_held_date": last_held_date,
                        "prev_weight_pct": prev_wt_clean,
                        "prev_shares": prev_sh_clean,
                        "change_shares": change_sh,
                        "change_weight_pct": change_wt,
                    }
                )
                if change_sh is not None:
                    all_diffs.append(change_sh)
                    if meta["is_active"]:
                        active_diffs.append(change_sh)
                    else:
                        passive_diffs.append(change_sh)
                    base_dates.append(base_d)
                    cur_dates.append(cur_d)
                    if change_sh < 0.0:
                        selling_count += 1

        window_exits.sort(
            key=lambda row: (
                -abs(_finite_float(row.get("change_shares"), 0.0)),
                -_finite_float(row.get("prev_weight_pct"), 0.0),
                str(row["etf_id"]),
            )
        )
        comparable_count = len(all_diffs)
        if comparable_count == 0:
            has_window_activity = bool(current_etf_ids or window_exits)
            windows[win_key] = {
                "days": k,
                "start_date": None,
                "end_date": None,
                "comparable_etf_count": 0,
                "net_change_shares": None if has_window_activity else 0,
                "active_net_change_shares": None if has_window_activity else 0,
                "passive_net_change_shares": None if has_window_activity else 0,
                "buying_etf_count": 0,
                "selling_etf_count": 0,
                "new_entry_count": 0,
                "exited_etf_count": len(window_exits),
                "signal": "insufficient_history" if has_window_activity else "none",
                "exits": window_exits,
            }
        else:
            net_fin = _safe_sum(all_diffs)
            windows[win_key] = {
                "days": k,
                "start_date": min(base_dates) if base_dates else None,
                "end_date": max(cur_dates) if cur_dates else None,
                "comparable_etf_count": comparable_count,
                "net_change_shares": _safe_round_int(net_fin),
                "active_net_change_shares": (
                    _safe_round_int(_safe_sum(active_diffs)) if active_diffs else 0
                ),
                "passive_net_change_shares": (
                    _safe_round_int(_safe_sum(passive_diffs)) if passive_diffs else 0
                ),
                "buying_etf_count": buying_count,
                "selling_etf_count": selling_count,
                "new_entry_count": new_entry_count,
                "exited_etf_count": len(window_exits),
                "signal": _classify_window_signal(buying_count, selling_count, net_fin),
                "exits": window_exits,
            }

    # 2) Per-ETF consecutive buy/sell streak and 20-session cadence
    for eid in sorted(current_etf_ids):
        dates = etf_dates_desc.get(eid) or []
        etf_map = stock_rows_by_etf_date.get(eid) or {}
        max_steps = min(20, max(0, len(dates) - 1))
        streak_days = 0
        streak_sign = 0
        streak_open = True
        buy_days = 0
        sell_days = 0
        comparable_days = 0
        for idx in range(max_steps):
            d_new = dates[idx]
            d_old = dates[idx + 1]
            in_new = d_new in etf_map
            in_old = d_old in etf_map
            sh_new = _clean_nonneg_float(etf_map[d_new][1]) if in_new else 0.0
            sh_old = _clean_nonneg_float(etf_map[d_old][1]) if in_old else 0.0
            if sh_new is None or sh_old is None:
                streak_open = False
                continue
            step_diff = sh_new - sh_old
            if not math.isfinite(step_diff):
                streak_open = False
                continue
            comparable_days += 1
            if step_diff > 0.0:
                buy_days += 1
                step_sign = 1
            elif step_diff < 0.0:
                sell_days += 1
                step_sign = -1
            else:
                step_sign = 0

            if streak_open:
                if idx == 0:
                    if step_sign != 0:
                        streak_sign = step_sign
                        streak_days = step_sign
                    else:
                        streak_open = False
                elif step_sign == streak_sign and streak_sign != 0:
                    streak_days += streak_sign
                else:
                    streak_open = False

        by_etf[eid]["streak_days"] = streak_days
        by_etf[eid]["buy_days_20d"] = buy_days
        by_etf[eid]["sell_days_20d"] = sell_days
        by_etf[eid]["comparable_days_20d"] = comparable_days

    # 3) Carry-forward daily history across relevant ETFs (up to 30 latest dates)
    etf_date_sets = {eid: set(etf_dates_desc[eid]) for eid in relevant_etfs}
    all_dates_asc = sorted({d for eid in relevant_etfs for d in etf_dates_desc[eid]})

    seen_disclosure: dict[str, bool] = {eid: False for eid in relevant_etfs}
    last_held: dict[str, bool] = {eid: False for eid in relevant_etfs}
    last_shares: dict[str, float | None] = {eid: 0.0 for eid in relevant_etfs}
    last_weight: dict[str, float | None] = {eid: 0.0 for eid in relevant_etfs}

    raw_history: list[dict[str, Any]] = []
    for d in all_dates_asc:
        day_deltas: list[float] = []
        day_active_deltas: list[float] = []
        day_passive_deltas: list[float] = []
        day_overflow = False
        day_active_overflow = False
        day_passive_overflow = False

        for eid in relevant_etfs:
            if d not in etf_date_sets[eid]:
                continue
            etf_map = stock_rows_by_etf_date[eid]
            is_act = etf_meta[eid]["is_active"]
            cur_held = d in etf_map
            if cur_held:
                cur_wt = _clean_nonneg_float(etf_map[d][0])
                cur_sh = _clean_nonneg_float(etf_map[d][1])
            else:
                cur_wt = 0.0
                cur_sh = 0.0

            if seen_disclosure[eid]:
                prev_sh = last_shares[eid]
                if cur_sh is not None and prev_sh is not None:
                    delta = cur_sh - prev_sh
                    if math.isfinite(delta):
                        delta_clean = _clean_zero(delta)
                        day_deltas.append(delta_clean)
                        if is_act:
                            day_active_deltas.append(delta_clean)
                        else:
                            day_passive_deltas.append(delta_clean)
                    else:
                        day_overflow = True
                        if is_act:
                            day_active_overflow = True
                        else:
                            day_passive_overflow = True

            seen_disclosure[eid] = True
            last_held[eid] = cur_held
            last_shares[eid] = cur_sh
            last_weight[eid] = cur_wt

        held_eids = [eid for eid in relevant_etfs if seen_disclosure[eid] and last_held[eid]]
        active_held = [eid for eid in held_eids if etf_meta[eid]["is_active"]]
        passive_held = [eid for eid in held_eids if not etf_meta[eid]["is_active"]]

        total_sh_vals = [last_shares[e] for e in held_eids if last_shares[e] is not None]
        active_sh_vals = [last_shares[e] for e in active_held if last_shares[e] is not None]
        passive_sh_vals = [last_shares[e] for e in passive_held if last_shares[e] is not None]

        total_wt_vals = [last_weight[e] for e in held_eids if last_weight[e] is not None]
        active_wt_vals = [last_weight[e] for e in active_held if last_weight[e] is not None]
        passive_wt_vals = [last_weight[e] for e in passive_held if last_weight[e] is not None]

        if day_overflow:
            net_ch = None
        elif day_deltas:
            net_ch = _safe_round_int(_safe_sum(day_deltas))
        else:
            net_ch = None

        if day_active_overflow:
            act_net_ch = None
        elif day_active_deltas:
            act_net_ch = _safe_round_int(_safe_sum(day_active_deltas))
        elif day_deltas:
            act_net_ch = 0
        else:
            act_net_ch = None

        if day_passive_overflow:
            pas_net_ch = None
        elif day_passive_deltas:
            pas_net_ch = _safe_round_int(_safe_sum(day_passive_deltas))
        elif day_deltas:
            pas_net_ch = 0
        else:
            pas_net_ch = None

        raw_history.append(
            {
                "date": d,
                "total_shares": _safe_round_int(_safe_sum(total_sh_vals)),
                "active_shares": _safe_round_int(_safe_sum(active_sh_vals)),
                "passive_shares": _safe_round_int(_safe_sum(passive_sh_vals)),
                "holder_count": len(held_eids),
                "active_holder_count": len(active_held),
                "passive_holder_count": len(passive_held),
                "total_weight_pct": _safe_round(_safe_sum(total_wt_vals), 2),
                "active_weight_pct": _safe_round(_safe_sum(active_wt_vals), 2),
                "passive_weight_pct": _safe_round(_safe_sum(passive_wt_vals), 2),
                "net_change_shares": net_ch,
                "active_net_change_shares": act_net_ch,
                "passive_net_change_shares": pas_net_ch,
            }
        )

    history = raw_history[-ETF_TREND_MAX_HISTORY_DATES:]
    first_held_idx = next(
        (idx for idx, pt in enumerate(history) if pt["holder_count"] > 0),
        None,
    )
    if first_held_idx is None:
        history = []
    elif first_held_idx > 1:
        history = history[first_held_idx - 1 :]

    default_window = "5d" if windows["5d"]["comparable_etf_count"] > 0 else "1d"
    primary_win = None
    for candidate_key in ("20d", "10d", "5d", "1d"):
        if windows[candidate_key]["comparable_etf_count"] > 0:
            primary_win = windows[candidate_key]
            break

    if primary_win is None:
        direction = (
            "insufficient_history"
            if (current_etf_ids or any(w["exited_etf_count"] > 0 for w in windows.values()))
            else "none"
        )
    elif primary_win["signal"] == "net_inflow":
        direction = "accumulating"
    elif primary_win["signal"] == "net_outflow":
        direction = "distributing"
    elif primary_win["buying_etf_count"] == 0 and primary_win["selling_etf_count"] == 0:
        direction = "flat"
    else:
        direction = "mixed"

    return {
        "available_sessions": len(history),
        "first_date": history[0]["date"] if history else None,
        "last_date": history[-1]["date"] if history else None,
        "default_window": default_window,
        "direction": direction,
        "history": history,
        "windows": windows,
        "by_etf": by_etf,
    }


def build_stock_etf_exposure_from_history(
    stock_id: str,
    etf_dates_desc: dict[str, list[str]],
    etf_meta: dict[str, dict[str, Any]],
    stock_rows_by_etf_date: dict[str, dict[str, tuple[Any, Any]]],
) -> dict[str, Any]:
    """Build complete per-stock ETF exposure + multi-period trend from bounded snapshot maps."""
    if not stock_rows_by_etf_date:
        return empty_etf_exposure_payload(stock_id)

    items: list[dict[str, Any]] = []
    recent_exits: list[dict[str, Any]] = []
    current_etf_ids: set[str] = set()

    for eid in sorted(stock_rows_by_etf_date):
        dates = etf_dates_desc.get(eid) or []
        meta = etf_meta.get(eid)
        if not dates or meta is None:
            continue
        etf_map = stock_rows_by_etf_date[eid]
        cur_d = dates[0]
        prev_d = dates[1] if len(dates) >= 2 else None

        if cur_d in etf_map:
            current_etf_ids.add(eid)
            cur_wt_raw, cur_sh_raw = etf_map[cur_d]
            cur_sh = _finite_float(cur_sh_raw, 0.0)
            weight_clean = _optional_finite_float(cur_wt_raw)
            if prev_d is not None:
                prev_sh_raw = etf_map[prev_d][1] if prev_d in etf_map else None
                prev_sh = _finite_float(prev_sh_raw, 0.0)
                raw_diff = cur_sh - prev_sh
                change_shares: float | None = (
                    _clean_zero(raw_diff) if math.isfinite(raw_diff) else None
                )
            else:
                change_shares = None
            items.append(
                {
                    "etf_id": eid,
                    "etf_name": meta["etf_name"],
                    "is_active": meta["is_active"],
                    "as_of": cur_d,
                    "weight_pct": weight_clean,
                    "shares": cur_sh,
                    "change_shares": change_shares,
                }
            )
        elif prev_d is not None and prev_d < cur_d and prev_d in etf_map:
            prev_wt_raw, prev_sh_raw = etf_map[prev_d]
            prev_wt_clean = _clean_nonneg_float(prev_wt_raw)
            prev_sh_clean = _clean_nonneg_float(prev_sh_raw)
            change_sh: float | None = (
                _clean_zero(-prev_sh_clean)
                if prev_sh_clean is not None and math.isfinite(-prev_sh_clean)
                else None
            )
            change_wt: float | None = (
                _clean_zero(-prev_wt_clean)
                if prev_wt_clean is not None and math.isfinite(-prev_wt_clean)
                else None
            )
            recent_exits.append(
                {
                    "etf_id": eid,
                    "etf_name": meta["etf_name"],
                    "is_active": meta["is_active"],
                    "prev_date": prev_d,
                    "cur_date": cur_d,
                    "prev_weight_pct": prev_wt_clean,
                    "prev_shares": prev_sh_clean,
                    "change_shares": change_sh,
                    "change_weight_pct": change_wt,
                }
            )

    trend = _compute_stock_etf_trend(
        etf_dates_desc,
        etf_meta,
        stock_rows_by_etf_date,
        current_etf_ids,
    )
    return build_stock_etf_exposure(stock_id, items, recent_exits, trend=trend)


def stock_etf_reverse_lookup(
    db: Session,
    stock_id: str,
    as_of: date | str | None = None,
) -> dict[str, Any]:
    """用個股反查：哪些 ETF 持有它、權重、最近一次增減與完整清倉退場（單次 SQL CTE）。"""
    scoped_ids = _scoped_etf_ids(db)
    if scoped_ids == []:
        return {
            "stock_id": stock_id,
            "holder_count": 0,
            "items": [],
            "exited_etf_count": 0,
            "recent_exits": [],
        }
    as_of_iso = _normalize_as_of(as_of)
    where_clauses: list[str] = []
    params: dict[str, Any] = {"sid": stock_id}
    if as_of_iso is not None:
        where_clauses.append("date <= :as_of")
        params["as_of"] = as_of_iso
    if scoped_ids is not None:
        where_clauses.append("etf_id IN :scoped_ids")
        params["scoped_ids"] = scoped_ids
    date_where = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""
    stmt = text(
        f"""
        WITH etf_dates AS (
          SELECT etf_id, date,
                 ROW_NUMBER() OVER (PARTITION BY etf_id ORDER BY date DESC) AS rn
          FROM (SELECT DISTINCT etf_id, date FROM etf_holdings {date_where}) d
        ), latest_pair AS (
          SELECT etf_id,
                 MAX(CASE WHEN rn = 1 THEN date END) AS cur_date,
                 MAX(CASE WHEN rn = 2 THEN date END) AS prev_date
          FROM etf_dates
          WHERE rn <= 2
          GROUP BY etf_id
        )
        SELECT 'current' AS row_kind,
               h.etf_id, b.name, b.is_active, lp.cur_date, lp.prev_date,
               h.weight_pct AS cur_weight_pct, h.shares AS cur_shares,
               p.weight_pct AS prev_weight_pct, p.shares AS prev_shares
        FROM latest_pair lp
        JOIN etf_holdings h
          ON h.etf_id = lp.etf_id AND h.date = lp.cur_date AND h.stock_id = :sid
        JOIN etf_basic b ON b.etf_id = h.etf_id
        LEFT JOIN etf_holdings p
          ON p.etf_id = lp.etf_id AND p.date = lp.prev_date AND p.stock_id = :sid

        UNION ALL

        SELECT 'exit' AS row_kind,
               p.etf_id, b.name, b.is_active, lp.cur_date, lp.prev_date,
               NULL AS cur_weight_pct, NULL AS cur_shares,
               p.weight_pct AS prev_weight_pct, p.shares AS prev_shares
        FROM latest_pair lp
        JOIN etf_holdings p
          ON p.etf_id = lp.etf_id AND p.date = lp.prev_date AND p.stock_id = :sid
        JOIN etf_basic b ON b.etf_id = p.etf_id
        LEFT JOIN etf_holdings h
          ON h.etf_id = lp.etf_id AND h.date = lp.cur_date AND h.stock_id = :sid
        WHERE lp.prev_date IS NOT NULL
          AND lp.prev_date < lp.cur_date
          AND h.stock_id IS NULL
        """
    )
    if scoped_ids is not None:
        stmt = stmt.bindparams(bindparam("scoped_ids", expanding=True))
    rows = db.execute(stmt, params).fetchall()
    items: list[dict[str, Any]] = []
    recent_exits: list[dict[str, Any]] = []
    for (
        row_kind,
        eid,
        name,
        is_active,
        cur_d,
        prev_d,
        cur_wt_raw,
        cur_sh_raw,
        prev_wt_raw,
        prev_sh_raw,
    ) in rows:
        if row_kind == "current":
            cur_sh = _finite_float(cur_sh_raw, 0.0)
            weight_clean = _optional_finite_float(cur_wt_raw)
            if prev_d is not None:
                prev_sh = _finite_float(prev_sh_raw, 0.0)
                raw_diff = cur_sh - prev_sh
                change_shares: float | None = (
                    _clean_zero(raw_diff) if math.isfinite(raw_diff) else None
                )
            else:
                change_shares = None
            items.append({
                "etf_id": str(eid),
                "etf_name": name,
                "is_active": bool(is_active),
                "as_of": str(cur_d),
                "weight_pct": weight_clean,
                "shares": cur_sh,
                "change_shares": change_shares,
            })
        else:
            prev_wt_clean = _clean_nonneg_float(prev_wt_raw)
            prev_sh_clean = _clean_nonneg_float(prev_sh_raw)
            change_sh: float | None = (
                _clean_zero(-prev_sh_clean)
                if prev_sh_clean is not None and math.isfinite(-prev_sh_clean)
                else None
            )
            change_wt: float | None = (
                _clean_zero(-prev_wt_clean)
                if prev_wt_clean is not None and math.isfinite(-prev_wt_clean)
                else None
            )
            recent_exits.append({
                "etf_id": str(eid),
                "etf_name": name,
                "is_active": bool(is_active),
                "prev_date": str(prev_d),
                "cur_date": str(cur_d),
                "prev_weight_pct": prev_wt_clean,
                "prev_shares": prev_sh_clean,
                "change_shares": change_sh,
                "change_weight_pct": change_wt,
            })
    items.sort(key=lambda row: (-_finite_float(row.get("weight_pct"), 0.0), str(row["etf_id"])))
    recent_exits.sort(
        key=lambda row: (
            -abs(_finite_float(row.get("change_shares"), 0.0)),
            -_finite_float(row.get("prev_weight_pct"), 0.0),
            str(row["etf_id"]),
        )
    )
    return {
        "stock_id": stock_id,
        "holder_count": len(items),
        "items": items,
        "exited_etf_count": len(recent_exits),
        "recent_exits": recent_exits,
    }


def empty_etf_exposure_payload(stock_id: str) -> dict[str, Any]:
    """Canonical empty per-stock ETF exposure contract (shared by live API & static export)."""
    return {
        "stock_id": stock_id,
        "holder_count": 0,
        "items": [],
        "exited_etf_count": 0,
        "recent_exits": [],
        "total_weight_pct": 0.0,
        "net_change_shares": 0,
        "buying_etf_count": 0,
        "selling_etf_count": 0,
        "signal": "none",
        "top_holdings": [],
        "top_buying": [],
        "top_selling": [],
        "trend": empty_etf_trend_payload(),
    }


def build_stock_etf_exposure(
    stock_id: str,
    items: list[dict[str, Any]],
    recent_exits: list[dict[str, Any]] | None = None,
    trend: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build deterministic per-stock ETF exposure dict from current holders, exits, and trend."""
    sorted_items = sorted(
        list(items or []),
        key=lambda row: (-_finite_float(row.get("weight_pct"), 0.0), str(row.get("etf_id") or "")),
    )
    sorted_exits = sorted(
        list(recent_exits or []),
        key=lambda row: (
            -abs(_finite_float(row.get("change_shares"), 0.0)),
            -_finite_float(row.get("prev_weight_pct"), 0.0),
            str(row.get("etf_id") or ""),
        ),
    )
    if not sorted_items and not sorted_exits:
        base_empty = empty_etf_exposure_payload(stock_id)
        if trend is not None:
            has_trend_data = bool(
                trend.get("available_sessions")
                or any(
                    (w or {}).get("exited_etf_count", 0) > 0
                    for w in (trend.get("windows") or {}).values()
                )
            )
            if has_trend_data:
                base_empty["trend"] = trend
        return base_empty

    comparable_items = [
        row for row in sorted_items if _optional_finite_float(row.get("change_shares")) is not None
    ]
    comparable_exits = [
        row for row in sorted_exits if _optional_finite_float(row.get("change_shares")) is not None
    ]
    comparable_all = comparable_items + comparable_exits

    buying = [
        row for row in comparable_items if _finite_float(row.get("change_shares"), 0.0) > 0.0
    ]
    selling_items = [
        row for row in comparable_items if _finite_float(row.get("change_shares"), 0.0) < 0.0
    ]
    selling_exits = [
        row for row in comparable_exits if _finite_float(row.get("change_shares"), 0.0) < 0.0
    ]
    buying_etf_count = len(buying)
    selling_etf_count = len(selling_items) + len(selling_exits)

    top_buying = sorted(
        buying,
        key=lambda row: (
            -_finite_float(row.get("change_shares"), 0.0),
            str(row.get("etf_id") or ""),
        ),
    )[:5]
    normalized_exit_sells = [
        {
            "etf_id": str(row.get("etf_id") or ""),
            "etf_name": row.get("etf_name"),
            "is_active": bool(row.get("is_active")),
            "as_of": row.get("cur_date"),
            "weight_pct": 0.0,
            "shares": 0.0,
            "change_shares": _optional_finite_float(row.get("change_shares")),
        }
        for row in selling_exits
    ]
    top_selling = sorted(
        selling_items + normalized_exit_sells,
        key=lambda row: (
            _finite_float(row.get("change_shares"), 0.0),
            str(row.get("etf_id") or ""),
        ),
    )[:5]

    if not comparable_all:
        net_change_shares: int | None = None
        signal = "insufficient_history"
    else:
        raw_net_change = sum(
            _finite_float(row.get("change_shares"), 0.0) for row in comparable_all
        )
        net_change_fin = raw_net_change if math.isfinite(raw_net_change) else None
        net_change_shares = round(net_change_fin) if net_change_fin is not None else None
        signal = _classify_window_signal(buying_etf_count, selling_etf_count, net_change_fin)

    raw_total_weight = sum(_finite_float(row.get("weight_pct"), 0.0) for row in sorted_items)
    total_weight_pct = round(raw_total_weight, 2) if math.isfinite(raw_total_weight) else None
    resolved_trend = (
        trend
        if trend is not None
        else _synthesize_single_step_trend(
            sorted_items,
            sorted_exits,
            net_change_shares,
            buying_etf_count,
            selling_etf_count,
            signal,
        )
    )
    return {
        "stock_id": stock_id,
        "holder_count": len(sorted_items),
        "items": sorted_items,
        "exited_etf_count": len(sorted_exits),
        "recent_exits": sorted_exits,
        "total_weight_pct": total_weight_pct,
        "net_change_shares": net_change_shares,
        "buying_etf_count": buying_etf_count,
        "selling_etf_count": selling_etf_count,
        "signal": signal,
        "top_holdings": sorted_items[:8],
        "top_buying": top_buying,
        "top_selling": top_selling,
        "trend": resolved_trend,
    }


def stock_etf_exposure(
    db: Session,
    stock_id: str,
    as_of: date | str | None = None,
) -> dict[str, Any]:
    """Compact ETF holding/flow + multi-period trend interpretation for one stock workbench."""
    etf_dates_desc, etf_meta, rows_by_stock = load_etf_exposure_history_snapshot(
        db,
        stock_id=str(stock_id),
        as_of=as_of,
    )
    stock_rows = rows_by_stock.get(str(stock_id))
    if not stock_rows:
        return empty_etf_exposure_payload(stock_id)
    return build_stock_etf_exposure_from_history(
        stock_id,
        etf_dates_desc,
        etf_meta,
        stock_rows,
    )


def etf_top_holdings_ranking(
    db: Session,
    only_active: bool = True,
    limit: int = 50,
    as_of: date | str | None = None,
) -> dict[str, Any]:
    """ETF 重倉股排行：最新快照中，個股被持有的合計權重與 ETF 檔數。"""
    as_of_iso = _normalize_as_of(as_of)
    scoped_ids = _scoped_etf_ids(db)
    if scoped_ids == []:
        return {"as_of": None, "items": []}
    has_basic = True if scoped_ids is not None else _has_etf_basic_rows(db)
    basic_join = (
        "JOIN etf_basic b ON b.etf_id = h.etf_id"
        if has_basic
        else "LEFT JOIN etf_basic b ON b.etf_id = h.etf_id"
    )
    is_active_expr = "b.is_active" if has_basic else "COALESCE(b.is_active, 0)"
    cond = f"AND {is_active_expr}=1" if only_active else ""
    scoped_cond = "AND h.etf_id IN :scoped_ids" if scoped_ids is not None else ""
    as_of_h_cond = "AND h.date <= :as_of" if as_of_iso is not None else ""
    latest_params: dict[str, Any] = {}
    if as_of_iso is not None:
        latest_params["as_of"] = as_of_iso
    latest_stmt = text(
        f"""
        SELECT MAX(h.date)
        FROM etf_holdings h
        {basic_join}
        WHERE 1=1 {as_of_h_cond} {cond} {scoped_cond}
        """
    )
    if scoped_ids is not None:
        latest_stmt = latest_stmt.bindparams(bindparam("scoped_ids", expanding=True))
        latest_params["scoped_ids"] = scoped_ids
    latest_row = db.execute(latest_stmt, latest_params).fetchone()
    latest = str(latest_row[0]) if latest_row and latest_row[0] else None
    if not latest:
        return {"as_of": None, "items": []}

    as_of_cond = "AND h2.date <= :as_of" if as_of_iso is not None else ""
    params: dict[str, Any] = {"n": limit}
    if as_of_iso is not None:
        params["as_of"] = as_of_iso
    rows_stmt = text(
        f"""
        SELECT h.stock_id, MAX(h.stock_name) AS stock_name,
               COUNT(DISTINCT h.etf_id) AS etf_count,
               SUM(
                   CASE
                       WHEN typeof(h.weight_pct) IN ('integer', 'real')
                        AND h.weight_pct >= 0 AND h.weight_pct < 9e999
                       THEN h.weight_pct ELSE 0.0
                   END
               ) AS total_weight,
               AVG(
                   CASE
                       WHEN typeof(h.weight_pct) IN ('integer', 'real')
                        AND h.weight_pct >= 0 AND h.weight_pct < 9e999
                       THEN h.weight_pct ELSE NULL
                   END
               ) AS avg_weight
        FROM etf_holdings h
        {basic_join}
        WHERE h.date = (
            SELECT MAX(date) FROM etf_holdings h2
            WHERE h2.etf_id = h.etf_id {as_of_cond}
        )
          {cond} {scoped_cond}
        GROUP BY h.stock_id
        ORDER BY etf_count DESC, total_weight DESC, h.stock_id ASC
        LIMIT :n
        """
    )
    if scoped_ids is not None:
        rows_stmt = rows_stmt.bindparams(bindparam("scoped_ids", expanding=True))
        params["scoped_ids"] = scoped_ids
    rows = db.execute(rows_stmt, params).fetchall()
    items = [
        {
            "stock_id": str(r[0]),
            "stock_name": r[1],
            "etf_count": int(r[2]),
            "total_weight_pct": round(_finite_float(r[3]), 2),
            "avg_weight_pct": round(_finite_float(r[4]), 2),
        }
        for r in rows
    ]
    items.sort(key=lambda row: (-row["etf_count"], -row["total_weight_pct"], row["stock_id"]))
    return {"as_of": latest, "items": items}


def cleanup_old_holdings(db: Session, keep_days: int = 90) -> int:
    cutoff = (date.today() - timedelta(days=keep_days)).isoformat()
    r = db.execute(
        text("DELETE FROM etf_holdings WHERE date < :d"), {"d": cutoff}
    ).rowcount
    db.commit()
    return int(r or 0)


# ---------------------------------------------------------------------------
# 5) 歷史回補（GitHub active-etf-crawler CSV）+ 每日加減倉彙總
# ---------------------------------------------------------------------------

def import_etf_snapshot_csv(db: Session, etf_id: str, csv_text: str) -> dict[str, Any]:
    """匯入單一 ETF 快照 CSV（active-etf-crawler 格式）。"""
    now_s = datetime.now().isoformat(timespec="seconds")
    reader = csv.DictReader(io.StringIO(csv_text.lstrip("\ufeff")))
    batch: list[dict[str, Any]] = []
    snap_date: str | None = None
    for row in reader:
        raw_date = str(row.get("date") or "").strip()
        if not raw_date:
            continue
        snap_date = raw_date[:10]
        sym = str(row.get("symbol") or "").strip().replace(".TW", "").replace(".tw", "")
        if not sym:
            continue
        batch.append({
            "date": snap_date,
            "etf_id": etf_id,
            "stock_id": sym,
            "stock_name": str(row.get("name") or "").strip(),
            "weight_pct": float(row.get("weight_percent") or 0),
            "shares": float(str(row.get("shares") or "0").replace(",", "")),
            "updated_at": now_s,
        })
    if not batch:
        return {"etf_id": etf_id, "upserted": 0, "date": None}
    upsert_many(db, _HOLDING_UPSERT_SQL, batch)
    db.commit()
    return {"etf_id": etf_id, "upserted": len(batch), "date": snap_date}


def _github_list_snapshot_files(etf_id: str) -> list[str]:
    sym = f"{etf_id}.TW"
    url = f"{GITHUB_ACTIVE_ETF_REPO}/{sym}/snapshots"
    resp = requests.get(url, timeout=30, headers=_HEADERS)
    resp.raise_for_status()
    data = resp.json()
    if not isinstance(data, list):
        return []
    return sorted(
        x["name"] for x in data if isinstance(x, dict) and str(x.get("name", "")).endswith(".csv")
    )


def import_github_active_etf_history(
    db: Session,
    etf_ids: list[str] | None = None,
    max_files_per_etf: int = 60,
) -> dict[str, Any]:
    """
    從 GitHub active-etf-crawler 回補歷史每日快照（免費公開 CSV）。
    目前涵蓋 00981A / 00991A / 00992A / 00403A 約 40 個交易日。
    """
    ids = etf_ids or list(GITHUB_TRACKED_ETFS)
    imported_files = 0
    imported_rows = 0
    errors: list[dict[str, str]] = []
    for eid in ids:
        try:
            files = _github_list_snapshot_files(eid)[-max_files_per_etf:]
            for fname in files:
                sym = f"{eid}.TW"
                raw_url = GITHUB_ACTIVE_ETF_RAW.format(sym=sym, fname=fname)
                csv_text = requests.get(raw_url, timeout=30, headers=_HEADERS).text
                res = import_etf_snapshot_csv(db, eid, csv_text)
                imported_files += 1
                imported_rows += int(res.get("upserted") or 0)
        except Exception as exc:
            errors.append({"etf_id": eid, "error": str(exc)[:200]})
    return {
        "etf_ids": ids,
        "imported_files": imported_files,
        "imported_rows": imported_rows,
        "errors": errors,
    }


def daily_etf_changes(
    db: Session,
    as_of: str | None = None,
    only_active: bool = True,
    limit: int = 200,
) -> dict[str, Any]:
    """
    彙總所有 ETF 相對前一快照日的持股加減碼明細（每日加減倉）。
    """
    scoped_ids = _scoped_etf_ids(db)
    if scoped_ids == []:
        return {
            "as_of": None,
            "prev_date": None,
            "count": 0,
            "items": [],
            "message": "尚無可加減倉比較（需至少兩個快照日；可執行 import-github-history 回補）",
        }
    has_basic = True if scoped_ids is not None else _has_etf_basic_rows(db)
    basic_join = (
        "JOIN etf_basic b ON b.etf_id = h.etf_id"
        if has_basic
        else "LEFT JOIN etf_basic b ON b.etf_id = h.etf_id"
    )
    is_active_expr = "b.is_active" if has_basic else "COALESCE(b.is_active, 0)"
    name_expr = "b.name" if has_basic else "COALESCE(b.name, h.etf_id)"
    cond = f"AND {is_active_expr}=1" if only_active else ""
    scoped_cond = "AND h.etf_id IN :scoped_ids" if scoped_ids is not None else ""
    etfs_stmt = text(
        f"""
        SELECT DISTINCT h.etf_id, {name_expr}
        FROM etf_holdings h
        {basic_join}
        WHERE 1=1 {cond} {scoped_cond}
        ORDER BY h.etf_id
        """
    )
    etfs_params: dict[str, Any] = {}
    if scoped_ids is not None:
        etfs_stmt = etfs_stmt.bindparams(bindparam("scoped_ids", expanding=True))
        etfs_params["scoped_ids"] = scoped_ids
    etfs = db.execute(etfs_stmt, etfs_params).fetchall()
    closes_cache: dict[str, dict[str, float]] = {}
    items: list[dict[str, Any]] = []
    included_dates: list[tuple[str, str | None]] = []
    for eid, ename in etfs:
        diff = etf_holdings_diff(db, str(eid), as_of=as_of, closes_cache=closes_cache)
        if diff.get("is_baseline") or not diff.get("items"):
            continue
        diff_as_of = diff.get("as_of")
        diff_prev = diff.get("prev_date")
        if diff_as_of:
            included_dates.append((str(diff_as_of), str(diff_prev) if diff_prev else None))
        for row in diff["items"]:
            if row.get("status") in ("unchanged", "baseline"):
                continue
            items.append({
                "etf_id": str(eid),
                "etf_name": ename,
                "as_of": diff_as_of,
                "prev_date": diff_prev,
                **row,
            })
    as_of_used = max((d for d, _ in included_dates), default=None)
    prev_candidates = [p for d, p in included_dates if d == as_of_used and p]
    prev_used = max(prev_candidates) if prev_candidates else None
    items.sort(
        key=lambda x: (
            x.get("change_value") is None,
            -abs(_finite_float(x.get("change_value"), 0.0)),
            -abs(_finite_float(x.get("change_shares"), 0.0)),
            str(x.get("etf_id") or ""),
            str(x.get("stock_id") or ""),
        )
    )
    if limit > 0:
        items = items[:limit]
    return {
        "as_of": as_of_used,
        "prev_date": prev_used,
        "count": len(items),
        "items": items,
        "message": None if items else "尚無可加減倉比較（需至少兩個快照日；可執行 import-github-history 回補）",
    }


def ensure_etf_history_ready(db: Session) -> dict[str, Any]:
    """若快照不足兩日，自動回補 GitHub 歷史並抓取最新 MoneyDJ。"""
    st = etf_data_status(db)
    out: dict[str, Any] = {"status_before": st}
    if db.execute(text("SELECT COUNT(*) FROM etf_basic")).fetchone()[0] == 0:
        load_etf_list(db)
    if int(st.get("snapshot_days") or 0) < 2:
        out["github_import"] = import_github_active_etf_history(db)
    if int(st.get("etf_with_holdings") or 0) < 10:
        out["moneydj_load"] = load_etf_holdings(db, max_workers=4)
    out["status_after"] = etf_data_status(db)
    return out
