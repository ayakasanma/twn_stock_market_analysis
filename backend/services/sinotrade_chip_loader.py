from __future__ import annotations

import math
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, timedelta
from urllib.parse import urlparse, parse_qs

import requests
from lxml import html
from sqlalchemy import delete, text as sql_text
from sqlalchemy.orm import Session
from urllib3.exceptions import InsecureRequestWarning
import urllib3

from backend.models import DailyChip


SINO_ZCO_URL = "https://stockchannelnew.sinotrade.com.tw/z/zc/zco/zco_{stock_id}.djhtm"
SINO_ZCO_RANGE_URL = "https://stockchannelnew.sinotrade.com.tw/z/zc/zco/zco.djhtm?a={stock_id}&e={start}&f={end}"
_HEADERS = {"User-Agent": "Mozilla/5.0 stock-analysis-mainforce-loader"}
LATEST_SNAPSHOT_MIN_ROWS = 8
SNAPSHOT_ROW_FLOOR_POLICY = "min(8,max(1,floor(kline_volume_lots)))"
urllib3.disable_warnings(InsecureRequestWarning)


def _to_int(v: str | None) -> int:
    if not v:
        return 0
    s = str(v).replace(",", "").strip()
    try:
        return int(float(s))
    except Exception:
        return 0


def minimum_snapshot_rows_for_volume(
    volume_lots: object,
    *,
    default_rows: int = LATEST_SNAPSHOT_MIN_ROWS,
) -> int:
    """Return a feasible meaningful-branch floor for a stock's traded volume.

    Eight meaningful branches remain the normal anti-regression floor. A stock
    that traded fewer than eight board lots cannot reliably expose eight active
    branch rows, so its floor is bounded by the observed positive lot volume.
    """
    default = max(1, int(default_rows or 1))
    try:
        volume = float(volume_lots)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(volume) or volume <= 0:
        return default
    return min(default, max(1, math.floor(volume)))


def _extract_bhid(href: str | None) -> str:
    if not href:
        return ""
    try:
        q = parse_qs(urlparse(href).query)
        bhid = (q.get("BHID") or [""])[0]
        if bhid:
            return bhid.strip()
    except Exception:
        pass
    m = re.search(r"BHID=([^&]+)", href)
    return m.group(1).strip() if m else ""


def _parse_mainforce_html(text: str) -> tuple[date | None, list[dict]]:
    # 例：單位：張　最後更新日：2026/04/22
    m = re.search(r"最後更新日：\s*([0-9]{4})/([0-9]{2})/([0-9]{2})", text)
    trade_date = None
    if m:
        trade_date = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))

    tree = html.fromstring(text)
    tables = tree.xpath("//table[@id='oMainTable']")
    if not tables:
        raise ValueError("Sinotrade mainforce table is missing")
    # 每列同時包含「買超券商」與「賣超券商」
    tr_nodes = tables[0].xpath(".//tr[td[@class='t4t1']]")
    agg: dict[str, dict] = {}
    for tr in tr_nodes:
        tds = tr.xpath("./td")
        if len(tds) < 10:
            # The live table ends with two four-cell total/cost summary rows
            # that reuse the t4t1 class. They are not branch rankings.
            if len(tds) == 4:
                labels = (
                    tds[0].text_content().strip(),
                    tds[2].text_content().strip(),
                )
                if labels in {
                    ("合計買超張數", "合計賣超張數"),
                    ("平均買超成本", "平均賣超成本"),
                }:
                    continue
            raise ValueError("Sinotrade mainforce row has fewer than 10 columns")
        # 第一組（買超券商）
        a1 = tds[0].xpath(".//a")
        n1 = (a1[0].text_content().strip() if a1 else tds[0].text_content().strip())
        id1 = _extract_bhid(a1[0].get("href") if a1 else "")
        b1 = _to_int(tds[1].text_content())
        s1 = _to_int(tds[2].text_content())
        # 第二組（賣超券商）
        a2 = tds[5].xpath(".//a")
        n2 = (a2[0].text_content().strip() if a2 else tds[5].text_content().strip())
        id2 = _extract_bhid(a2[0].get("href") if a2 else "")
        b2 = _to_int(tds[6].text_content())
        s2 = _to_int(tds[7].text_content())

        for tid, name, buy, sell in ((id1, n1, b1, s1), (id2, n2, b2, s2)):
            tid = (tid or "")[:16]
            if not tid:
                # fallback: 用券商名稱切一段當 id
                tid = (name or "")[:16]
            if not tid:
                continue
            if tid not in agg:
                agg[tid] = {
                    "securities_trader_id": tid,
                    "securities_trader": (name or "")[:64],
                    "buy": 0,
                    "sell": 0,
                }
            agg[tid]["buy"] += int(buy)
            agg[tid]["sell"] += int(sell)
            if name and len(name) > len(agg[tid]["securities_trader"]):
                agg[tid]["securities_trader"] = name[:64]

    return trade_date, list(agg.values())


def _validated_snapshot_items(
    items: object,
    *,
    min_rows: int = 1,
) -> tuple[list[dict], str | None]:
    """Validate a complete ranking snapshot before it is allowed to replace cache rows.

    The parser contract produces integer, non-negative buy/sell counts. Requiring a
    named, unique branch and at least one non-zero count is intentionally modest for
    historical pages. The latest all-market refresh passes a stricter row floor so
    a partially broken HTML selector cannot replace a complete current snapshot.
    """
    if not isinstance(items, list) or not items:
        return [], "empty_snapshot"

    normalized: list[dict] = []
    seen_ids: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            return [], "untrusted_snapshot_invalid_item"

        trader_id = str(item.get("securities_trader_id") or "").strip()[:16]
        trader_name = str(item.get("securities_trader") or "").strip()[:64]
        buy = item.get("buy")
        sell = item.get("sell")
        if not trader_id or not trader_name or trader_id in seen_ids:
            return [], "untrusted_snapshot_invalid_branch"
        if (
            isinstance(buy, bool)
            or isinstance(sell, bool)
            or not isinstance(buy, int)
            or not isinstance(sell, int)
            or buy < 0
            or sell < 0
        ):
            return [], "untrusted_snapshot_invalid_volume"

        seen_ids.add(trader_id)
        # A zero/zero branch contributes no ranking information and can be a
        # parser-padding artifact. It must not help a snapshot reach its floor.
        if buy == 0 and sell == 0:
            continue
        normalized.append(
            {
                "securities_trader_id": trader_id,
                "securities_trader": trader_name,
                "buy": buy,
                "sell": sell,
            }
        )

    if not normalized:
        return [], "untrusted_snapshot_no_activity"
    if len(normalized) < max(1, int(min_rows or 1)):
        return [], "untrusted_snapshot_too_few_rows"
    return normalized, None


def _fetch_sinotrade_mainforce(stock_id: str) -> tuple[date | None, list[dict]]:
    """
    抓永豐主力進出頁（zco_{stock}.djhtm）並解析為券商買賣列表。
    回傳 (trade_date, rows)。
    rows 欄位：securities_trader_id, securities_trader, buy, sell
    """
    url = SINO_ZCO_URL.format(stock_id=stock_id)
    r = requests.get(url, timeout=30, verify=False, headers=_HEADERS)
    r.raise_for_status()
    # 頁面宣告 big5；以 big5 解碼可避免中文亂碼
    text = r.content.decode("big5", errors="ignore")

    return _parse_mainforce_html(text)


def _fetch_sinotrade_mainforce_by_date(stock_id: str, d: date) -> tuple[date | None, list[dict]]:
    ds = d.isoformat()
    url = SINO_ZCO_RANGE_URL.format(stock_id=stock_id, start=ds, end=ds)
    r = requests.get(url, timeout=30, verify=False, headers=_HEADERS)
    r.raise_for_status()
    text = r.content.decode("big5", errors="ignore")
    return _parse_mainforce_html(text)


def _fetch_sinotrade_mainforce_for_expected_date(
    stock_id: str,
    expected_trade_date: date,
) -> tuple[date | None, list[dict], str]:
    """Prefer the latest page, then use the exact-date page when it is stale."""
    latest_error: Exception | None = None
    latest_date: date | None = None
    latest_items: list[dict] = []
    try:
        latest_date, latest_items = _fetch_sinotrade_mainforce(stock_id)
        if latest_date == expected_trade_date and latest_items:
            return latest_date, latest_items, "latest"
    except (requests.RequestException, ValueError) as exc:
        latest_error = exc

    try:
        dated_date, dated_items = _fetch_sinotrade_mainforce_by_date(
            stock_id,
            expected_trade_date,
        )
        if dated_date == expected_trade_date and dated_items:
            return dated_date, dated_items, "exact_date_fallback"
    except requests.RequestException:
        if latest_error is not None:
            raise latest_error
        raise
    except ValueError:
        if latest_error is not None:
            raise latest_error

    if latest_error is not None:
        raise latest_error
    return latest_date, latest_items, "latest"


def load_sinotrade_daily_chip(
    db: Session,
    stock_ids: list[str],
    trade_date_override: date | None = None,
    max_workers: int = 10,
    include_details: bool = True,
    minimum_rows_by_stock: dict[str, int] | None = None,
    expected_trade_date: date | None = None,
    network_attempts: int = 2,
) -> dict:
    """
    從永豐主力進出頁抓取多檔分點並寫入 daily_chip。
    """
    ids = [str(sid).strip() for sid in stock_ids if str(sid).strip()]
    row_floors = {
        str(stock_id): max(1, min(LATEST_SNAPSHOT_MIN_ROWS, int(value or 1)))
        for stock_id, value in (minimum_rows_by_stock or {}).items()
    }
    request_attempt_limit = max(1, min(int(network_attempts or 1), 2))

    def fetch_one(sid: str, request_attempt: int) -> dict:
        try:
            if expected_trade_date is None:
                trade_date, items = _fetch_sinotrade_mainforce(sid)
                source_route = "latest"
            else:
                trade_date, items, source_route = (
                    _fetch_sinotrade_mainforce_for_expected_date(
                        sid,
                        expected_trade_date,
                    )
                )
            source_trade_date = str(trade_date) if trade_date is not None else None
            if expected_trade_date is not None and trade_date != expected_trade_date:
                return {
                    "stock_id": sid,
                    "loaded": 0,
                    "skipped": "untrusted_snapshot_wrong_date",
                    "source_trade_date": source_trade_date,
                    "expected_trade_date": expected_trade_date.isoformat(),
                    "received_rows": len(items),
                    "request_attempts": request_attempt,
                    "source_route": source_route,
                    "items": [],
                }
            d = trade_date_override or trade_date
            if d is None:
                return {
                    "stock_id": sid,
                    "loaded": 0,
                    "error": "無法解析交易日",
                    "request_attempts": request_attempt,
                    "items": [],
                }
            return {
                "stock_id": sid,
                "trade_date": str(d),
                "source_trade_date": source_trade_date,
                "loaded": len(items),
                "request_attempts": request_attempt,
                "source_route": source_route,
                "items": items,
            }
        except requests.RequestException as exc:
            return {
                "stock_id": sid,
                "loaded": 0,
                "error": str(exc),
                "request_attempts": request_attempt,
                "retryable_transport_error": True,
                "items": [],
            }
        except Exception as exc:
            return {
                "stock_id": sid,
                "loaded": 0,
                "error": str(exc),
                "request_attempts": request_attempt,
                "items": [],
            }

    def fetch_batch(batch_ids: list[str], *, workers: int, request_attempt: int) -> list[dict]:
        batch_results: list[dict] = []
        with ThreadPoolExecutor(max_workers=max(1, min(int(workers or 1), 12))) as pool:
            futures = [pool.submit(fetch_one, sid, request_attempt) for sid in batch_ids]
            for future in as_completed(futures):
                batch_results.append(future.result())
        return batch_results

    initial_workers = max(1, min(int(max_workers or 1), 12))
    fetched_by_stock = {
        result["stock_id"]: result
        for result in fetch_batch(ids, workers=initial_workers, request_attempt=1)
    }
    for request_attempt in range(2, request_attempt_limit + 1):
        retry_ids = sorted(
            sid
            for sid, result in fetched_by_stock.items()
            if result.get("retryable_transport_error")
        )
        if not retry_ids:
            break
        # Retry only transient transport failures after the first market-wide
        # pass, at lower concurrency so the retry wave cannot starve untouched
        # stocks or recreate the original synchronized timeout pressure.
        time.sleep(float(request_attempt - 1))
        for result in fetch_batch(
            retry_ids,
            workers=min(4, initial_workers),
            request_attempt=request_attempt,
        ):
            fetched_by_stock[result["stock_id"]] = result
    fetched = list(fetched_by_stock.values())

    loaded_total = 0
    details: list[dict] = []
    for result in fetched:
        sid = result["stock_id"]
        minimum_rows = row_floors.get(sid, LATEST_SNAPSHOT_MIN_ROWS)
        if result.get("error"):
            details.append(
                {
                    "stock_id": sid,
                    "loaded": 0,
                    "error": result["error"],
                    "minimum_rows": minimum_rows,
                    "request_attempts": int(result.get("request_attempts") or 1),
                    "source_route": result.get("source_route"),
                }
            )
            continue
        if result.get("skipped"):
            details.append(
                {
                    "stock_id": sid,
                    "loaded": 0,
                    "skipped": result["skipped"],
                    "source_trade_date": result.get("source_trade_date"),
                    "expected_trade_date": result.get("expected_trade_date"),
                    "received_rows": int(result.get("received_rows") or 0),
                    "minimum_rows": minimum_rows,
                    "request_attempts": int(result.get("request_attempts") or 1),
                    "source_route": result.get("source_route"),
                }
            )
            continue
        items, snapshot_issue = _validated_snapshot_items(
            result.get("items"),
            min_rows=minimum_rows,
        )
        if snapshot_issue:
            details.append(
                {
                    "stock_id": sid,
                    "trade_date": result.get("trade_date"),
                    "loaded": 0,
                    "skipped": snapshot_issue,
                    "received_rows": len(result.get("items") or []),
                    "minimum_rows": minimum_rows,
                    "request_attempts": int(result.get("request_attempts") or 1),
                    "source_route": result.get("source_route"),
                }
            )
            continue
        try:
            d = date.fromisoformat(str(result["trade_date"]))
            db.execute(
                delete(DailyChip).where(
                    DailyChip.stock_id == sid,
                    DailyChip.date == d,
                )
            )
            n = 0
            for it in items:
                rec = DailyChip(
                    date=d,
                    stock_id=sid,
                    securities_trader_id=it["securities_trader_id"],
                    securities_trader=it["securities_trader"],
                    price=None,
                    buy=int(it["buy"]),
                    sell=int(it["sell"]),
                )
                db.add(rec)
                n += 1
            db.commit()
            loaded_total += n
            details.append(
                {
                    "stock_id": sid,
                    "trade_date": str(d),
                    "source_trade_date": result.get("source_trade_date"),
                    "loaded": n,
                    "minimum_rows": minimum_rows,
                    "request_attempts": int(result.get("request_attempts") or 1),
                    "source_route": result.get("source_route"),
                }
            )
        except Exception as exc:
            db.rollback()
            details.append(
                {
                    "stock_id": sid,
                    "loaded": 0,
                    "error": str(exc),
                    "minimum_rows": minimum_rows,
                    "request_attempts": int(result.get("request_attempts") or 1),
                }
            )

    failures = sorted(
        (row for row in details if row.get("error")),
        key=lambda row: str(row.get("stock_id") or ""),
    )
    skipped = sorted(
        (row for row in details if row.get("skipped")),
        key=lambda row: str(row.get("stock_id") or ""),
    )
    source_date_counts: dict[str, int] = {}
    for row in details:
        source_trade_date = row.get("source_trade_date") or row.get("trade_date")
        if int(row.get("loaded") or 0) <= 0 or not source_trade_date:
            continue
        source_date = str(source_trade_date)
        source_date_counts[source_date] = source_date_counts.get(source_date, 0) + 1
    source_date_counts = dict(sorted(source_date_counts.items()))
    loaded_counts = [
        int(row.get("loaded") or 0)
        for row in details
        if int(row.get("loaded") or 0) > 0
    ]
    loaded_details = [row for row in details if int(row.get("loaded") or 0) > 0]
    row_floor_counts = {
        str(floor): sum(
            1
            for sid in ids
            if row_floors.get(sid, LATEST_SNAPSHOT_MIN_ROWS) == floor
        )
        for floor in range(1, LATEST_SNAPSHOT_MIN_ROWS + 1)
    }
    row_floor_counts = {key: value for key, value in row_floor_counts.items() if value}
    output = {
        "loaded_total": loaded_total,
        "stocks_requested": len(ids),
        "stocks_loaded": sum(1 for row in details if int(row.get("loaded") or 0) > 0),
        "min_loaded_rows": min(loaded_counts) if loaded_counts else 0,
        "minimum_snapshot_rows": LATEST_SNAPSHOT_MIN_ROWS,
        "maximum_network_attempts_per_stock": request_attempt_limit,
        "stocks_retried": sum(
            1 for row in details if int(row.get("request_attempts") or 1) > 1
        ),
        "retry_recovered_stocks": sum(
            1
            for row in loaded_details
            if int(row.get("request_attempts") or 1) > 1
        ),
        "retry_failed_stocks": sum(
            1
            for row in details
            if int(row.get("request_attempts") or 1) > 1
            and int(row.get("loaded") or 0) <= 0
        ),
        "row_floor_policy": SNAPSHOT_ROW_FLOOR_POLICY,
        "stocks_with_adaptive_floor": sum(
            1
            for sid in ids
            if row_floors.get(sid, LATEST_SNAPSHOT_MIN_ROWS) < LATEST_SNAPSHOT_MIN_ROWS
        ),
        "row_floor_counts": row_floor_counts,
        "full_density_stocks": sum(
            1
            for row in loaded_details
            if int(row.get("loaded") or 0) >= LATEST_SNAPSHOT_MIN_ROWS
        ),
        "sparse_valid_stocks": sum(
            1
            for row in loaded_details
            if 0 < int(row.get("loaded") or 0) < LATEST_SNAPSHOT_MIN_ROWS
        ),
        "untrusted_default_floor_stocks": sum(
            1
            for row in skipped
            if int(row.get("minimum_rows") or LATEST_SNAPSHOT_MIN_ROWS)
            >= LATEST_SNAPSHOT_MIN_ROWS
        ),
        "untrusted_adaptive_floor_stocks": sum(
            1
            for row in skipped
            if int(row.get("minimum_rows") or LATEST_SNAPSHOT_MIN_ROWS)
            < LATEST_SNAPSHOT_MIN_ROWS
        ),
        "stocks_below_required_rows": sum(
            1
            for row in details
            if int(row.get("loaded") or 0) > 0
            and int(row.get("loaded") or 0) < int(row.get("minimum_rows") or 1)
        ),
        "source_date_counts": source_date_counts,
        "source_route_counts": {
            route: sum(
                1
                for row in details
                if int(row.get("loaded") or 0) > 0 and row.get("source_route") == route
            )
            for route in ("latest", "exact_date_fallback")
            if any(
                int(row.get("loaded") or 0) > 0 and row.get("source_route") == route
                for row in details
            )
        },
        "trade_dates": list(source_date_counts),
        "stocks_empty_or_untrusted": len(skipped),
        "skipped_count": len(skipped),
        "skipped": skipped[:50],
        "failed_count": len(failures),
        "failed": failures[:50],
    }
    if include_details:
        output["items"] = details
    return output


def purge_low_density_daily_chip_snapshots(
    db: Session,
    snapshot_date: date,
    *,
    min_rows: int = LATEST_SNAPSHOT_MIN_ROWS,
    minimum_rows_by_stock: dict[str, int] | None = None,
) -> dict:
    """Remove legacy partial snapshots so they remain unknown, not trusted coverage.

    A current refresh still preserves every previously complete snapshot when the
    upstream page is empty or malformed. This only removes already-invalid rows
    below the production per-stock density contract, which older loaders may have
    committed before that contract existed.
    """
    threshold = max(1, int(min_rows or 1))
    rows = db.execute(
        sql_text(
            """
            SELECT
              stock_id,
              COUNT(*) AS rows_n,
              SUM(
                CASE WHEN COALESCE(buy, 0) > 0 OR COALESCE(sell, 0) > 0
                     THEN 1 ELSE 0 END
              ) AS meaningful_rows_n
            FROM daily_chip
            WHERE date=:snapshot_date
            GROUP BY stock_id
            HAVING SUM(
              CASE WHEN COALESCE(buy, 0) > 0 OR COALESCE(sell, 0) > 0
                   THEN 1 ELSE 0 END
            ) < :min_rows
            """
        ),
        {"snapshot_date": snapshot_date, "min_rows": threshold},
    ).fetchall()
    row_floors = {
        str(stock_id): max(1, min(threshold, int(value or 1)))
        for stock_id, value in (minimum_rows_by_stock or {}).items()
    }
    rejected_rows = [
        row
        for row in rows
        if int(row[2] or 0) < row_floors.get(str(row[0]), threshold)
    ]
    stock_ids = [str(row[0]) for row in rejected_rows]
    removed_rows = sum(int(row[1] or 0) for row in rejected_rows)
    if stock_ids:
        db.execute(
            delete(DailyChip).where(
                DailyChip.date == snapshot_date,
                DailyChip.stock_id.in_(stock_ids),
            )
        )
        db.commit()
    return {
        "date": snapshot_date.isoformat(),
        "minimum_rows": threshold,
        "row_floor_policy": SNAPSHOT_ROW_FLOOR_POLICY,
        "stocks_removed": len(stock_ids),
        "rows_removed": removed_rows,
    }


def load_sinotrade_daily_chip_history(
    db: Session,
    stock_ids: list[str],
    start_date: date,
    end_date: date,
    weekdays_only: bool = True,
) -> dict:
    """
    依日期區間回補永豐主力進出到 daily_chip。
    透過 zco.djhtm?a=...&e=YYYY-MM-DD&f=YYYY-MM-DD 單日查詢實作。
    """
    if end_date < start_date:
        return {"loaded_total": 0, "days": 0, "items": [], "error": "end_date 不可早於 start_date"}

    loaded_total = 0
    day_count = 0
    details: list[dict] = []
    tasks: list[tuple[date, str]] = []

    ids = list(dict.fromkeys(str(sid).strip() for sid in stock_ids if str(sid).strip()))
    existing: set[tuple[str, date]] = set()
    trading_pairs: list[tuple[str, date]] = []
    if ids:
        placeholders = ",".join(f":sid{i}" for i in range(len(ids)))
        params = {"start": start_date, "end": end_date, **{f"sid{i}": sid for i, sid in enumerate(ids)}}
        # Use each stock's actual valid K-line sessions. This avoids weekend and
        # holiday HTTP calls, and it naturally skips dates before a recent IPO.
        trading_rows = db.execute(
            sql_text(
                f"""
                SELECT stock_id, date
                FROM kline_technical
                WHERE stock_id IN ({placeholders})
                  AND date BETWEEN :start AND :end
                  AND open IS NOT NULL AND high IS NOT NULL
                  AND low IS NOT NULL AND close IS NOT NULL
                  AND open>0 AND high>0 AND low>0 AND close>0
                  AND volume IS NOT NULL AND volume>0
                ORDER BY stock_id, date
                """
            ),
            params,
        ).fetchall()
        def _db_date(value: object) -> date:
            return value if isinstance(value, date) else date.fromisoformat(str(value)[:10])

        trading_pairs = [(str(row[0]), _db_date(row[1])) for row in trading_rows]
        existing_rows = db.execute(
            sql_text(
                f"""
                SELECT DISTINCT stock_id, date
                FROM daily_chip
                WHERE stock_id IN ({placeholders})
                  AND date BETWEEN :start AND :end
                """
            ),
            params,
        ).fetchall()
        existing = {(str(row[0]), _db_date(row[1])) for row in existing_rows}

    if trading_pairs:
        tasks = [(d, sid) for sid, d in trading_pairs if (sid, d) not in existing]
        day_count = len({d for _, d in trading_pairs})
    else:
        # Schema-light local callers may not have K-lines; keep a bounded fallback.
        d = start_date
        while d <= end_date:
            if not weekdays_only or d.weekday() < 5:
                day_count += 1
                tasks.extend((d, sid) for sid in ids if (sid, d) not in existing)
            d += timedelta(days=1)

    def _fetch_one(task: tuple[date, str]) -> dict:
        d, sid = task
        try:
            trade_date, items = _fetch_sinotrade_mainforce_by_date(sid, d)
            if trade_date is None or trade_date != d:
                return {"stock_id": sid, "date": str(d), "loaded": 0, "skipped": "no_trade_or_no_data", "items": []}
            validated_items, snapshot_issue = _validated_snapshot_items(items)
            if snapshot_issue:
                return {
                    "stock_id": sid,
                    "date": str(d),
                    "loaded": 0,
                    "skipped": snapshot_issue,
                    "items": [],
                }
            return {
                "stock_id": sid,
                "date": str(d),
                "loaded": len(validated_items),
                "items": validated_items,
            }
        except ValueError as exc:
            # The dated public page uses the same HTML shell for an unavailable
            # historical ranking and for a valid response.  A missing ranking
            # table is therefore an explicit upstream coverage gap, not a
            # parser/network success and not a reason to manufacture zero rows.
            if str(exc) == "Sinotrade mainforce table is missing":
                return {
                    "stock_id": sid,
                    "date": str(d),
                    "loaded": 0,
                    "skipped": "upstream_history_unavailable",
                    "items": [],
                }
            return {"stock_id": sid, "date": str(d), "loaded": 0, "error": str(exc), "items": []}
        except Exception as e:
            return {"stock_id": sid, "date": str(d), "loaded": 0, "error": str(e), "items": []}

    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = [pool.submit(_fetch_one, t) for t in tasks]
        for fut in as_completed(futures):
            res = fut.result()
            if res.get("error"):
                details.append(res)
                continue
            if res.get("skipped"):
                details.append(res)
                continue
            n = 0
            d = date.fromisoformat(res["date"])
            sid = res["stock_id"]
            for it in res.get("items") or []:
                rec = DailyChip(
                    date=d,
                    stock_id=sid,
                    securities_trader_id=it["securities_trader_id"],
                    securities_trader=it["securities_trader"],
                    price=None,
                    buy=int(it["buy"]),
                    sell=int(it["sell"]),
                )
                db.merge(rec)
                n += 1
            if n:
                db.commit()
            loaded_total += n
            details.append({"stock_id": sid, "date": res["date"], "loaded": n})

    return {
        "loaded_total": loaded_total,
        "days": day_count,
        "stocks": len(ids),
        "tasks_planned": len(tasks),
        "tasks_skipped_existing": len(existing),
        "items": details,
    }
