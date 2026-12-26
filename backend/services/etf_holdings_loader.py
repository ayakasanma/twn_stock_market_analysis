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
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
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
GITHUB_ACTIVE_ETF_REPO = "https://api.github.com/repos/zrkluke/active-etf-crawler/contents/data"
GITHUB_ACTIVE_ETF_RAW = (
    "https://raw.githubusercontent.com/zrkluke/active-etf-crawler/main/data/{sym}/snapshots/{fname}"
)
GITHUB_TRACKED_ETFS = ("00981A", "00991A", "00992A", "00403A")

_ETF_THEME_RULES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("高股息", "高息", "股利"), "高股息"),
    (("半導體",), "半導體"),
    (("AI", "人工智慧"), "AI 與算力"),
    (("科技", "電子"), "科技成長"),
    (("金融",), "金融"),
    (("電動車", "新能源", "綠能"), "電動車與綠能"),
    (("ESG", "永續", "低碳"), "ESG 永續"),
    (("台灣50", "臺灣50", "市值", "大盤"), "台灣大型權值"),
)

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
        # 發行商取簡稱第一段（如「主動統一台股增長」-> 統一）
        short = str(r.get("基金簡稱") or "").strip()
        issuer = ""
        m = re.match(r"^(?:主動)?(.{2})", short)
        if m:
            issuer = m.group(1)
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


# ---------------------------------------------------------------------------
# 2) MoneyDJ 每日持股
# ---------------------------------------------------------------------------

def fetch_moneydj_holdings(etf_id: str, timeout: int = 30) -> tuple[str, list[dict[str, Any]]]:
    """抓取單一 ETF 的 MoneyDJ 持股明細。回傳 (資料日期 ISO, rows)。"""
    url = MONEYDJ_HOLDINGS_URL.format(etf_id=etf_id)
    resp = requests.get(url, timeout=timeout, headers=_HEADERS)
    resp.raise_for_status()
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
    """抓取追蹤清單所有 ETF 的最新持股快照並 UPSERT。"""
    if not etf_ids:
        etf_ids = select_tracked_etf_ids(db, include_passive, passive_limit)
    now_s = datetime.now().isoformat(timespec="seconds")
    ok, failed = 0, []
    upserted = 0
    results: list[tuple[str, str, list[dict[str, Any]]]] = []

    def _one(eid: str):
        # 輕微節流避免對 MoneyDJ 造成壓力
        time.sleep(0.2)
        return eid, *fetch_moneydj_holdings(eid)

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

    for eid, data_date, rows in results:
        batch = [
            {
                "date": data_date,
                "etf_id": eid,
                "stock_id": r["stock_id"],
                "stock_name": r["stock_name"],
                "weight_pct": r["weight_pct"],
                "shares": r["shares"],
                "updated_at": now_s,
            }
            for r in rows
        ]
        upsert_many(db, _HOLDING_UPSERT_SQL, batch)
        upserted += len(batch)
        ok += 1
    db.commit()
    return {
        "etf_requested": len(etf_ids),
        "etf_loaded": ok,
        "holdings_upserted": upserted,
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
                AND close IS NOT NULL AND close > 0
                AND volume IS NOT NULL AND volume > 0
              GROUP BY stock_id
            ) latest ON latest.stock_id = k.stock_id AND latest.max_date = k.date
            WHERE k.close IS NOT NULL AND k.close > 0
            """
        ),
        {"sd": floor_d, "ed": str(d)[:10]},
    ).fetchall()
    return {
        str(r[0]): float(r[1])
        for r in rows
        if r and r[0] and r[1] is not None and math.isfinite(float(r[1])) and float(r[1]) > 0
    }


def _prev_holding_date(db: Session, etf_id: str, d: str) -> str | None:
    row = db.execute(
        text("SELECT MAX(date) FROM etf_holdings WHERE etf_id=:e AND date < :d"),
        {"e": etf_id, "d": d},
    ).fetchone()
    return str(row[0]) if row and row[0] else None


def latest_holding_date(db: Session, etf_id: str | None = None) -> str | None:
    if etf_id:
        row = db.execute(
            text("SELECT MAX(date) FROM etf_holdings WHERE etf_id=:e"), {"e": etf_id}
        ).fetchone()
    else:
        row = db.execute(text("SELECT MAX(date) FROM etf_holdings")).fetchone()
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
    cur = {str(r[0]): {"name": r[1], "weight": r[2], "shares": float(r[3] or 0)} for r in cur_rows}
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
        prev = {str(r[0]): {"name": r[1], "weight": r[2], "shares": float(r[3] or 0)} for r in prev_rows}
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
        chg = 0.0 if baseline else cur_sh - prev_sh
        if baseline:
            status = "baseline"
        elif c and p:
            status = "increased" if chg > 0 else ("decreased" if chg < 0 else "unchanged")
        elif c:
            status = "added"
        else:
            status = "removed"
        price = closes.get(sid)
        items.append({
            "stock_id": sid,
            "stock_name": (c or p or {}).get("name", ""),
            "prev_shares": prev_sh,
            "cur_shares": cur_sh,
            "change_shares": chg,
            "change_value": round(chg * price) if (price is not None and not baseline) else None,
            "cur_weight_pct": c["weight"] if c else None,
            "prev_weight_pct": p["weight"] if p else None,
            "close": price,
            "status": status,
        })
    if baseline:
        items.sort(key=lambda x: x["cur_weight_pct"] or 0, reverse=True)
    else:
        items.sort(key=lambda x: abs(x["change_value"] or 0), reverse=True)
    net_value = None if baseline else sum(x["change_value"] or 0 for x in items)
    return {
        "etf_id": etf_id,
        "as_of": d,
        "prev_date": prev_d,
        "is_baseline": baseline,
        "net_buy_value": net_value,
        "changed_count": 0 if baseline else sum(1 for x in items if x["status"] != "unchanged"),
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
    cond = ""
    if only_active is True:
        cond = "AND b.is_active=1"
    elif only_active is False:
        cond = "AND b.is_active=0"
    etfs = db.execute(
        text(
            f"""
            SELECT DISTINCT h.etf_id, b.name, b.issuer, b.is_active
            FROM etf_holdings h
            JOIN etf_basic b ON b.etf_id = h.etf_id
            WHERE 1=1 {cond}
            ORDER BY b.is_active DESC, h.etf_id
            """
        )
    ).fetchall()
    closes_cache: dict[str, dict[str, float]] = {}
    out: list[dict[str, Any]] = []
    for eid, name, issuer, is_active in etfs:
        diff = etf_holdings_diff(db, str(eid), closes_cache=closes_cache)
        baseline = bool(diff.get("is_baseline"))
        top_in = [x for x in diff["items"] if (x["change_value"] or 0) > 0][:3]
        top_out = [x for x in diff["items"] if (x["change_value"] or 0) < 0][:3]
        current_holdings = [x for x in diff["items"] if x.get("status") != "removed"]
        weighted_holdings = sorted(
            (x for x in current_holdings if x.get("cur_weight_pct") is not None),
            key=lambda x: (-float(x["cur_weight_pct"] or 0.0), str(x["stock_id"])),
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
    return max(low, min(high, value))


def _finite_float(value: Any, default: float = 0.0) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return default
    return result if math.isfinite(result) else default


def _usable_market_view(view: Any) -> bool:
    if not isinstance(view, dict) or view.get("stance") not in {"bullish", "bearish"}:
        return False
    try:
        return math.isfinite(float(view.get("score")))
    except (TypeError, ValueError):
        return False


def _etf_theme(name: str, weighted_groups: dict[str, float], *, is_active: bool) -> str:
    normalized = str(name or "")
    upper_name = normalized.upper()
    for needles, label in _ETF_THEME_RULES:
        if any(str(needle).upper() in upper_name for needle in needles):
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


def etf_recommendations(
    db: Session,
    *,
    strategy_decisions: dict[str, dict[str, Any]] | None = None,
    strategy_as_of: str | None = None,
    only_active: bool | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """Rank tracked ETFs by current underlying trend, breadth and data quality.

    The holding-change value is intentionally not treated as investor fund flow:
    it describes the manager's portfolio adjustment and is shown separately.
    """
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
    market_score = (
        sum(_finite_float(view.get("score")) for view in usable_market_views)
        / len(usable_market_views)
        if usable_market_views
        else 0.0
    )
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

    condition = ""
    if only_active is True:
        condition = "AND b.is_active=1"
    elif only_active is False:
        condition = "AND b.is_active=0"
    holdings = db.execute(
        text(
            f"""
            SELECT h.etf_id, b.name, b.issuer, b.is_active, h.date,
                   h.stock_id, h.stock_name, h.weight_pct
            FROM etf_holdings h
            JOIN etf_basic b ON b.etf_id=h.etf_id
            WHERE h.date=(
                SELECT MAX(h2.date) FROM etf_holdings h2 WHERE h2.etf_id=h.etf_id
            ) {condition}
            ORDER BY h.etf_id, h.weight_pct DESC, h.stock_id
            """
        )
    ).fetchall()
    if not holdings:
        return {
            "as_of": None,
            "strategy_as_of": strategy_as_of,
            "market_context": {"label": "資料不足", "score": None, "bullish_ratio_pct": None},
            "count": 0,
            "items": [],
            "methodology": "尚無 ETF 持股快照，無法建立盤面匹配排序。",
        }

    market_as_of_row = db.execute(
        text(
            """
            SELECT MAX(date) FROM kline_technical
            WHERE open>0 AND high>0 AND low>0 AND close>0 AND volume>0
            """
        )
    ).fetchone()
    market_as_of = str(market_as_of_row[0])[:10] if market_as_of_row and market_as_of_row[0] else None

    momentum_rows = db.execute(
        text(
            """
            WITH held AS (
              SELECT DISTINCT h.stock_id
              FROM etf_holdings h
              WHERE h.date=(SELECT MAX(h2.date) FROM etf_holdings h2 WHERE h2.etf_id=h.etf_id)
            ), ranked AS (
              SELECT k.stock_id, k.close,
                     ROW_NUMBER() OVER (PARTITION BY k.stock_id ORDER BY k.date DESC) AS rn
              FROM kline_technical k
              JOIN held ON held.stock_id=k.stock_id
              WHERE k.open>0 AND k.high>0 AND k.low>0 AND k.close>0 AND k.volume>0
            )
            SELECT stock_id,
                   MAX(CASE WHEN rn=1 THEN close END) AS latest_close,
                   MAX(CASE WHEN rn=21 THEN close END) AS close_20_sessions_ago
            FROM ranked
            WHERE rn IN (1, 21)
            GROUP BY stock_id
            """
        )
    ).fetchall()
    returns_20d = {
        str(stock_id): (float(latest_close) / float(old_close) - 1.0) * 100.0
        for stock_id, latest_close, old_close in momentum_rows
        if latest_close and old_close and float(old_close) > 0
    }

    precise_groups: dict[str, str] = {}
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
        raw_weight_sum = sum(row["weight_pct"] for row in rows)
        has_weights = raw_weight_sum > 0.0
        total_weight = raw_weight_sum if has_weights else float(len(rows) or 1)
        decision_weight = 0.0
        decision_score_sum = 0.0
        bullish_weight = 0.0
        momentum_weight = 0.0
        momentum_sum = 0.0
        weighted_groups: dict[str, float] = {}
        for row in rows:
            weight = row["weight_pct"] if has_weights else 1.0
            stock_id = row["stock_id"]
            view = decision_views.get(stock_id)
            if _usable_market_view(view) and str(
                view.get("quality_status") or "usable"
            ) != "quarantined":
                decision_weight += weight
                decision_score_sum += weight * _finite_float(view.get("score"))
                if view.get("stance") == "bullish":
                    bullish_weight += weight
            if stock_id in returns_20d:
                momentum_weight += weight
                momentum_sum += weight * returns_20d[stock_id]
            group = precise_groups.get(stock_id)
            if group:
                weighted_groups[group] = weighted_groups.get(group, 0.0) + weight

        coverage_ratio = decision_weight / total_weight if total_weight > 0 else 0.0
        weighted_view_score = decision_score_sum / decision_weight if decision_weight > 0 else 0.0
        bullish_weight_pct = bullish_weight / decision_weight * 100.0 if decision_weight > 0 else 0.0
        momentum_coverage = momentum_weight / total_weight if total_weight > 0 else 0.0
        weighted_return = momentum_sum / momentum_weight if momentum_weight > 0 else 0.0
        top_ten_weight = sum(row["weight_pct"] for row in rows[:10])

        view_component = _clamp(50.0 + weighted_view_score * 0.5)
        momentum_component = _clamp(50.0 + weighted_return * 3.0)
        breadth_component = _clamp(bullish_weight_pct)
        diversification_component = _clamp(100.0 - max(0.0, top_ten_weight - 55.0) * 1.5, 35.0, 100.0)
        try:
            lag_days = (
                date.fromisoformat(str(market_as_of)) - date.fromisoformat(bucket["as_of"])
            ).days if market_as_of else 0
        except ValueError:
            lag_days = 99
        freshness = "current" if lag_days <= 0 else "recent" if lag_days <= 3 else "stale"
        freshness_component = 100.0 if freshness == "current" else 72.0 if freshness == "recent" else 25.0
        score = (
            view_component * 0.35
            + momentum_component * 0.25
            + breadth_component * 0.15
            + diversification_component * 0.15
            + freshness_component * 0.10
        )
        if market_score <= -12:
            score -= 4.0
        score = round(_clamp(score), 1)
        confidence = (
            "high"
            if coverage_ratio >= 0.8 and momentum_coverage >= 0.8 and freshness == "current"
            else "medium"
            if coverage_ratio >= 0.55 and momentum_coverage >= 0.55 and freshness != "stale"
            else "low"
        )
        theme = _etf_theme(bucket["name"], weighted_groups, is_active=bucket["is_active"])
        reasons = [
            f"成分股偏多權重 {bullish_weight_pct:.0f}%",
            f"成分股近 20 個交易日加權報酬 {weighted_return:+.1f}%",
            f"前十大持股集中度 {top_ten_weight:.1f}%",
        ]
        risk_flags: list[str] = []
        if freshness != "current":
            risk_flags.append(f"持股揭露落後盤面 {max(lag_days, 1)} 日")
        if coverage_ratio < 0.55:
            risk_flags.append("策略覆蓋不足")
        if top_ten_weight > 75:
            risk_flags.append("持股集中度偏高")
        if weighted_return < 0:
            risk_flags.append("近 20 日動能為負")
        recommendation_items.append(
            {
                **bucket,
                "theme": theme,
                "score": score,
                "action": _recommendation_action(score, coverage_ratio, freshness),
                "confidence": confidence,
                "freshness": freshness,
                "holding_count": len(rows),
                "strategy_coverage_pct": round(coverage_ratio * 100.0, 1),
                "momentum_coverage_pct": round(momentum_coverage * 100.0, 1),
                "bullish_weight_pct": round(bullish_weight_pct, 1),
                "weighted_view_score": round(weighted_view_score, 1),
                "weighted_return_20d_pct": round(weighted_return, 2),
                "top10_weight_pct": round(top_ten_weight, 1),
                "top_holdings": rows[:5],
                "reasons": reasons,
                "risk_flags": risk_flags,
            }
        )

    recommendation_items.sort(key=lambda row: (-row["score"], row["etf_id"]))
    for rank, row in enumerate(recommendation_items, start=1):
        row["rank"] = rank
    if limit > 0:
        recommendation_items = recommendation_items[:limit]
    return {
        "as_of": market_as_of,
        "strategy_as_of": strategy_as_of or market_as_of,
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
) -> dict[str, Any]:
    """
    跨 ETF 個股買賣超排行：近 N 個快照日內所有 ETF 對每檔個股的增減股數估值合計。
    """
    cond = "AND b.is_active=1" if only_active else ""
    dates = db.execute(
        text(
            f"""
            SELECT DISTINCT h.date
            FROM etf_holdings h
            JOIN etf_basic b ON b.etf_id = h.etf_id
            WHERE 1=1 {cond}
            ORDER BY h.date DESC
            LIMIT :n
            """
        ),
        {"n": days + 1},
    ).fetchall()
    dlist = sorted(str(r[0]) for r in dates if r and r[0])
    if not dlist:
        return {"as_of": None, "buys": [], "sells": [], "message": "尚無 ETF 持股資料"}
    if len(dlist) < 2:
        return {"as_of": dlist[-1], "buys": [], "sells": [], "message": "快照不足兩日，尚無法計算進出"}
    start_d, end_d = dlist[0], dlist[-1]

    rows = db.execute(
        text(
            f"""
            SELECT h.etf_id, h.stock_id, h.stock_name, h.date, h.shares
            FROM etf_holdings h
            JOIN etf_basic b ON b.etf_id = h.etf_id
            WHERE h.date >= :sd AND h.date <= :ed {cond}
            ORDER BY h.etf_id, h.stock_id, h.date
            """
        ),
        {"sd": start_d, "ed": end_d},
    ).fetchall()
    closes = _close_price_map(db, end_d)

    # 每檔 (etf, stock) 取期間首末快照的股數差
    series: dict[tuple[str, str], list[tuple[str, float]]] = {}
    names: dict[str, str] = {}
    etf_dates: dict[str, set[str]] = {}
    for eid, sid, sname, d, shares in rows:
        key = (str(eid), str(sid))
        series.setdefault(key, []).append((str(d), float(shares or 0)))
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
        if chg == 0:
            continue
        price = closes.get(sid)
        val = chg * price if price is not None else None
        a = agg.setdefault(
            sid,
            {"stock_id": sid, "stock_name": names.get(sid, ""), "total_change_shares": 0.0,
             "total_value": 0.0, "etf_count": 0, "etfs": []},
        )
        a["total_change_shares"] += chg
        if val is not None:
            a["total_value"] += val
        a["etf_count"] += 1
        a["etfs"].append({"etf_id": eid, "change_shares": chg, "value": round(val) if val is not None else None})

    ranked = list(agg.values())
    for a in ranked:
        a["total_value"] = round(a["total_value"])
        a["etfs"].sort(key=lambda x: abs(x["value"] or 0), reverse=True)
    buys = sorted([a for a in ranked if a["total_value"] > 0], key=lambda x: -x["total_value"])[:limit]
    sells = sorted([a for a in ranked if a["total_value"] < 0], key=lambda x: x["total_value"])[:limit]
    return {"as_of": end_d, "start_date": start_d, "days": days, "buys": buys, "sells": sells}


def stock_etf_reverse_lookup(db: Session, stock_id: str) -> dict[str, Any]:
    """用個股反查：哪些 ETF 持有它、權重、最近一次增減（單次 SQL CTE 避免 2N 查詢）。"""
    rows = db.execute(
        text(
            """
            WITH etf_dates AS (
              SELECT etf_id, date,
                     ROW_NUMBER() OVER (PARTITION BY etf_id ORDER BY date DESC) AS rn
              FROM (SELECT DISTINCT etf_id, date FROM etf_holdings) d
            ), latest_pair AS (
              SELECT etf_id,
                     MAX(CASE WHEN rn = 1 THEN date END) AS cur_date,
                     MAX(CASE WHEN rn = 2 THEN date END) AS prev_date
              FROM etf_dates
              WHERE rn <= 2
              GROUP BY etf_id
            )
            SELECT h.etf_id, b.name, b.is_active, lp.cur_date, h.weight_pct, h.shares,
                   lp.prev_date, p.shares AS prev_shares
            FROM latest_pair lp
            JOIN etf_holdings h
              ON h.etf_id = lp.etf_id AND h.date = lp.cur_date AND h.stock_id = :sid
            JOIN etf_basic b ON b.etf_id = h.etf_id
            LEFT JOIN etf_holdings p
              ON p.etf_id = lp.etf_id AND p.date = lp.prev_date AND p.stock_id = :sid
            ORDER BY h.weight_pct DESC, h.etf_id
            """
        ),
        {"sid": stock_id},
    ).fetchall()
    items: list[dict[str, Any]] = []
    for eid, name, is_active, cur_d, weight, shares, prev_d, prev_sh_raw in rows:
        cur_sh = float(shares or 0.0)
        if prev_d is not None:
            prev_sh = float(prev_sh_raw) if prev_sh_raw is not None else 0.0
            change_shares: float | None = cur_sh - prev_sh
        else:
            change_shares = None
        items.append({
            "etf_id": str(eid),
            "etf_name": name,
            "is_active": bool(is_active),
            "as_of": str(cur_d),
            "weight_pct": weight,
            "shares": cur_sh,
            "change_shares": change_shares,
        })
    return {"stock_id": stock_id, "holder_count": len(items), "items": items}


def stock_etf_exposure(db: Session, stock_id: str) -> dict[str, Any]:
    """Compact ETF holding/flow interpretation for one stock workbench."""
    payload = stock_etf_reverse_lookup(db, stock_id)
    items = payload.get("items") or []
    comparable = [row for row in items if row.get("change_shares") is not None]
    net_change = sum(float(row.get("change_shares") or 0.0) for row in comparable)
    buying = [row for row in comparable if float(row.get("change_shares") or 0.0) > 0]
    selling = [row for row in comparable if float(row.get("change_shares") or 0.0) < 0]
    ranked = sorted(items, key=lambda row: float(row.get("weight_pct") or 0.0), reverse=True)
    top_buying = sorted(buying, key=lambda row: float(row.get("change_shares") or 0.0), reverse=True)[:5]
    top_selling = sorted(selling, key=lambda row: float(row.get("change_shares") or 0.0))[:5]
    if not comparable:
        signal = "insufficient_history"
    elif net_change > 0 and len(buying) >= len(selling):
        signal = "net_inflow"
    elif net_change < 0 and len(selling) > len(buying):
        signal = "net_outflow"
    else:
        signal = "mixed"
    return {
        **payload,
        "total_weight_pct": round(sum(float(row.get("weight_pct") or 0.0) for row in items), 2),
        "net_change_shares": round(net_change),
        "buying_etf_count": len(buying),
        "selling_etf_count": len(selling),
        "signal": signal,
        "top_holdings": ranked[:8],
        "top_buying": top_buying,
        "top_selling": top_selling,
    }


def etf_top_holdings_ranking(db: Session, only_active: bool = True, limit: int = 50) -> dict[str, Any]:
    """ETF 重倉股排行：最新快照中，個股被持有的合計權重與 ETF 檔數。"""
    latest = latest_holding_date(db)
    if not latest:
        return {"as_of": None, "items": []}
    cond = "AND b.is_active=1" if only_active else ""
    rows = db.execute(
        text(
            f"""
            SELECT h.stock_id, MAX(h.stock_name) AS stock_name,
                   COUNT(DISTINCT h.etf_id) AS etf_count,
                   SUM(h.weight_pct) AS total_weight,
                   AVG(h.weight_pct) AS avg_weight
            FROM etf_holdings h
            JOIN etf_basic b ON b.etf_id = h.etf_id
            WHERE h.date = (SELECT MAX(date) FROM etf_holdings h2 WHERE h2.etf_id = h.etf_id)
              {cond}
            GROUP BY h.stock_id
            ORDER BY etf_count DESC, total_weight DESC
            LIMIT :n
            """
        ),
        {"n": limit},
    ).fetchall()
    items = [
        {
            "stock_id": str(r[0]),
            "stock_name": r[1],
            "etf_count": int(r[2]),
            "total_weight_pct": round(float(r[3] or 0), 2),
            "avg_weight_pct": round(float(r[4] or 0), 2),
        }
        for r in rows
    ]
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
    cond = ""
    if only_active:
        cond = "AND b.is_active=1"
    etfs = db.execute(
        text(
            f"""
            SELECT DISTINCT h.etf_id, b.name
            FROM etf_holdings h
            JOIN etf_basic b ON b.etf_id = h.etf_id
            WHERE 1=1 {cond}
            ORDER BY h.etf_id
            """
        )
    ).fetchall()
    closes_cache: dict[str, dict[str, float]] = {}
    items: list[dict[str, Any]] = []
    as_of_used: str | None = None
    prev_used: str | None = None
    for eid, ename in etfs:
        diff = etf_holdings_diff(db, str(eid), as_of=as_of, closes_cache=closes_cache)
        if diff.get("is_baseline") or not diff.get("items"):
            continue
        as_of_used = as_of_used or diff.get("as_of")
        prev_used = prev_used or diff.get("prev_date")
        for row in diff["items"]:
            if row.get("status") in ("unchanged", "baseline"):
                continue
            items.append({
                "etf_id": str(eid),
                "etf_name": ename,
                "as_of": diff.get("as_of"),
                "prev_date": diff.get("prev_date"),
                **row,
            })
    items.sort(key=lambda x: abs(x.get("change_value") or 0), reverse=True)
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
