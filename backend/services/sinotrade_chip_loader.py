from __future__ import annotations

import math
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from typing import Any, Sequence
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
DEFAULT_MAINFORCE_PROBE_STOCKS: tuple[str, ...] = (
    "2330",  # TSMC (TWSE liquid flagship)
    "2317",  # Hon Hai (TWSE liquid flagship)
    "2454",  # MediaTek (TWSE liquid flagship)
    "2308",  # Delta Electronics (TWSE liquid)
    "8358",  # Co-Tech (TPEx required stock)
    "3293",  # IGS (TPEx liquid)
)
DEFAULT_MAINFORCE_PROBE_MIN_BATCH_SIZE = 20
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


def _decode_branch_code(raw: str | None) -> str:
    value = str(raw or "").strip()
    if not value:
        return ""
    if len(value) >= 8 and len(value) % 4 == 0 and re.fullmatch(r"(?:00[0-9a-fA-F]{2})+", value):
        try:
            decoded = bytes.fromhex(value).decode("utf-16-be").strip()
            if decoded and all(32 < ord(ch) < 127 for ch in decoded):
                return decoded[:16]
        except Exception:
            pass
    return value[:16]


def _extract_bhid(href: str | None) -> str:
    """Extract the unique branch identifier from a Sinotrade zco broker link.

    Sinotrade links carry both ``b=<branch>`` (actual TWSE/TPEx branch code,
    either plain 4-char like ``9268`` or UTF-16BE ASCII hex like
    ``0039004200320051`` -> ``9B2Q``) and ``BHID=<hq>`` (headquarters broker
    code such as ``9200`` shared by every KGI branch). Prefer ``b=`` so
    distinct branches of the same brokerage are not collapsed together, and
    fall back to ``BHID=`` only when ``b=`` is absent.
    """
    if not href:
        return ""
    try:
        q = parse_qs(urlparse(href).query)
        branch = _decode_branch_code((q.get("b") or [""])[0])
        if branch:
            return branch
        bhid = _decode_branch_code((q.get("BHID") or [""])[0])
        if bhid:
            return bhid
    except Exception:
        pass
    m_b = re.search(r"(?:^|[?&])b=([^&]+)", href)
    if m_b:
        branch = _decode_branch_code(m_b.group(1))
        if branch:
            return branch
    m = re.search(r"(?:^|[?&])BHID=([^&]+)", href)
    return _decode_branch_code(m.group(1)) if m else ""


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


_ORIGINAL_REQUESTS_GET = requests.get
_HTTP_LOCAL = __import__("threading").local()


def _sinotrade_http_get(url: str) -> requests.Response:
    if requests.get is not _ORIGINAL_REQUESTS_GET:
        return requests.get(url, timeout=30, verify=False, headers=_HEADERS)
    sess = getattr(_HTTP_LOCAL, "session", None)
    if sess is None:
        sess = requests.Session()
        sess.headers.update(_HEADERS)
        _HTTP_LOCAL.session = sess
    return sess.get(url, timeout=30, verify=False)


def _fetch_sinotrade_mainforce(stock_id: str) -> tuple[date | None, list[dict]]:
    """
    抓永豐主力進出頁（zco_{stock}.djhtm）並解析為券商買賣列表。
    回傳 (trade_date, rows)。
    rows 欄位：securities_trader_id, securities_trader, buy, sell
    """
    url = SINO_ZCO_URL.format(stock_id=stock_id)
    r = _sinotrade_http_get(url)
    r.raise_for_status()
    # 頁面宣告 big5；以 big5 解碼可避免中文亂碼
    text = r.content.decode("big5", errors="ignore")

    return _parse_mainforce_html(text)


def _fetch_sinotrade_mainforce_by_date(stock_id: str, d: date) -> tuple[date | None, list[dict]]:
    ds = d.isoformat()
    url = SINO_ZCO_RANGE_URL.format(stock_id=stock_id, start=ds, end=ds)
    r = _sinotrade_http_get(url)
    r.raise_for_status()
    text = r.content.decode("big5", errors="ignore")
    return _parse_mainforce_html(text)


def resolve_mainforce_probe_stocks(
    candidate_stock_ids: Sequence[str] | None = None,
    sentinel_stock_ids: Sequence[str] | None = None,
    *,
    max_sentinels: int = 6,
) -> list[str]:
    """Choose a deterministic liquid sentinel set for pre-batch date probing.

    Uses explicit ``sentinel_stock_ids`` when supplied, otherwise parses
    ``DATA_REFRESH_MAINFORCE_PROBE_STOCKS`` or falls back to
    ``DEFAULT_MAINFORCE_PROBE_STOCKS``. When ``candidate_stock_ids`` is given,
    sentinels present in the candidate universe come first, padded from the
    front of ``candidate_stock_ids`` (typically sorted by volume DESC) up to
    ``max_sentinels``.
    """
    limit = max(1, int(max_sentinels or 1))
    if sentinel_stock_ids is not None:
        raw_sentinels = [str(s).strip() for s in sentinel_stock_ids if str(s).strip()]
    else:
        env_raw = os.getenv("DATA_REFRESH_MAINFORCE_PROBE_STOCKS", "").strip()
        if env_raw:
            raw_sentinels = [part.strip() for part in env_raw.split(",") if part.strip()]
        else:
            raw_sentinels = list(DEFAULT_MAINFORCE_PROBE_STOCKS)
    configured = list(dict.fromkeys(raw_sentinels))

    if candidate_stock_ids is None:
        return configured[:limit]

    candidates = list(dict.fromkeys(str(s).strip() for s in candidate_stock_ids if str(s).strip()))
    if not candidates:
        return []
    candidate_set = set(candidates)
    selected = [sid for sid in configured if sid in candidate_set]
    target_size = min(len(candidates), limit)
    for sid in candidates:
        if len(selected) >= target_size:
            break
        if sid not in selected:
            selected.append(sid)
    return selected[:target_size]


def _fetch_single_latest_snapshot(
    sid: str,
    *,
    request_attempt: int,
    expected_trade_date: date | None = None,
    trade_date_override: date | None = None,
) -> dict[str, Any]:
    try:
        trade_date, items = _fetch_sinotrade_mainforce(sid)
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


def _probe_sinotrade_mainforce_with_cache(
    expected_trade_date: date,
    sentinel_stock_ids: Sequence[str] | None = None,
    *,
    candidate_stock_ids: Sequence[str] | None = None,
    trade_date_override: date | None = None,
    min_matches: int | None = None,
    max_workers: int = 3,
    network_attempts: int = 2,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    sentinels = resolve_mainforce_probe_stocks(
        candidate_stock_ids=candidate_stock_ids,
        sentinel_stock_ids=sentinel_stock_ids,
    )
    expected_iso = expected_trade_date.isoformat()
    if not sentinels:
        return (
            {
                "ready": True,
                "reason": "no_sentinels",
                "expected_trade_date": expected_iso,
                "sentinels": [],
                "required_matches": 0,
                "matched_stocks": [],
                "stale_stocks": [],
                "future_stocks": [],
                "missing_date_stocks": [],
                "failed_stocks": [],
                "observed_date_counts": {},
                "observed_dates": [],
                "items": [],
            },
            {},
        )

    attempt_limit = max(1, min(int(network_attempts or 1), 2))
    workers = max(1, min(len(sentinels), int(max_workers or 1), 4))

    def _run_batch(batch_ids: list[str], req_attempt: int) -> dict[str, dict[str, Any]]:
        results: dict[str, dict[str, Any]] = {}
        with ThreadPoolExecutor(max_workers=min(workers, len(batch_ids))) as pool:
            futures = {
                pool.submit(
                    _fetch_single_latest_snapshot,
                    sid,
                    request_attempt=req_attempt,
                    expected_trade_date=expected_trade_date,
                    trade_date_override=trade_date_override,
                ): sid
                for sid in batch_ids
            }
            for future in as_completed(futures):
                res = future.result()
                results[res["stock_id"]] = res
        return results

    prefetched = _run_batch(sentinels, 1)
    for req_attempt in range(2, attempt_limit + 1):
        retry_ids = [
            sid
            for sid in sentinels
            if prefetched.get(sid, {}).get("retryable_transport_error")
        ]
        if not retry_ids:
            break
        time.sleep(float(req_attempt - 1))
        prefetched.update(_run_batch(retry_ids, req_attempt))

    matched_stocks: list[str] = []
    stale_stocks: list[str] = []
    future_stocks: list[str] = []
    missing_date_stocks: list[str] = []
    empty_or_untrusted_stocks: list[str] = []
    failed_stocks: list[str] = []
    observed_date_counts: dict[str, int] = {}
    probe_items: list[dict[str, Any]] = []

    for sid in sentinels:
        res = prefetched[sid]
        src_raw = res.get("source_trade_date")
        src_date: date | None = None
        if src_raw:
            try:
                src_date = date.fromisoformat(str(src_raw)[:10])
            except ValueError:
                src_date = None
        if src_date is not None:
            iso = src_date.isoformat()
            observed_date_counts[iso] = observed_date_counts.get(iso, 0) + 1

        if res.get("error"):
            failed_stocks.append(sid)
            status = "error"
        elif src_date == expected_trade_date:
            valid_items, snapshot_issue = _validated_snapshot_items(
                res.get("items"),
                min_rows=1,
            )
            if snapshot_issue is None and valid_items:
                matched_stocks.append(sid)
                status = "matched"
            else:
                empty_or_untrusted_stocks.append(sid)
                status = snapshot_issue or "empty_snapshot"
        elif src_date is not None and src_date < expected_trade_date:
            stale_stocks.append(sid)
            status = "stale_date"
        elif src_date is not None and src_date > expected_trade_date:
            future_stocks.append(sid)
            status = "future_date"
        else:
            missing_date_stocks.append(sid)
            status = "missing_date"

        item_summary: dict[str, Any] = {
            "stock_id": sid,
            "status": status,
            "source_trade_date": src_date.isoformat() if src_date is not None else None,
            "request_attempts": int(res.get("request_attempts") or 1),
        }
        if res.get("error"):
            item_summary["error"] = str(res["error"])[:300]
        else:
            item_summary["received_rows"] = int(
                res.get("received_rows") if res.get("skipped") else len(res.get("items") or [])
            )
        probe_items.append(item_summary)

    total = len(sentinels)
    required_matches = (
        max(1, min(total, int(min_matches)))
        if min_matches is not None
        else min(2, total)
    )
    ready = len(matched_stocks) >= required_matches and len(matched_stocks) >= len(stale_stocks)
    if ready:
        reason = "ready"
    elif not matched_stocks and stale_stocks:
        reason = "upstream_stale_date"
    elif matched_stocks and len(stale_stocks) > len(matched_stocks):
        reason = "upstream_partial_rollover"
    elif not matched_stocks and empty_or_untrusted_stocks:
        reason = "upstream_empty_or_untrusted"
    elif not matched_stocks and future_stocks:
        reason = "upstream_date_mismatch"
    elif not matched_stocks and len(failed_stocks) == total:
        reason = "upstream_unreachable"
    elif not matched_stocks and missing_date_stocks:
        reason = "upstream_missing_date"
    else:
        reason = "upstream_insufficient_matches"

    summary = {
        "ready": ready,
        "reason": reason,
        "expected_trade_date": expected_iso,
        "sentinels": sentinels,
        "required_matches": required_matches,
        "matched_stocks": matched_stocks,
        "stale_stocks": stale_stocks,
        "future_stocks": future_stocks,
        "missing_date_stocks": missing_date_stocks,
        "empty_or_untrusted_stocks": empty_or_untrusted_stocks,
        "failed_stocks": failed_stocks,
        "observed_date_counts": dict(sorted(observed_date_counts.items())),
        "observed_dates": sorted(observed_date_counts.keys()),
        "items": probe_items,
    }
    return summary, prefetched


def probe_sinotrade_mainforce_date(
    expected_trade_date: date,
    sentinel_stock_ids: Sequence[str] | None = None,
    *,
    candidate_stock_ids: Sequence[str] | None = None,
    min_matches: int | None = None,
    max_workers: int = 3,
    network_attempts: int = 2,
) -> dict[str, Any]:
    """Probe a small liquid sentinel set to confirm Sinotrade has rolled over."""
    summary, _ = _probe_sinotrade_mainforce_with_cache(
        expected_trade_date,
        sentinel_stock_ids=sentinel_stock_ids,
        candidate_stock_ids=candidate_stock_ids,
        min_matches=min_matches,
        max_workers=max_workers,
        network_attempts=network_attempts,
    )
    return summary


def load_sinotrade_daily_chip(
    db: Session,
    stock_ids: list[str],
    trade_date_override: date | None = None,
    max_workers: int = 10,
    include_details: bool = True,
    minimum_rows_by_stock: dict[str, int] | None = None,
    expected_trade_date: date | None = None,
    network_attempts: int = 2,
    probe_before_batch: bool | None = None,
    probe_stock_ids: Sequence[str] | None = None,
    probe_min_batch_size: int = DEFAULT_MAINFORCE_PROBE_MIN_BATCH_SIZE,
) -> dict:
    """
    從永豐主力進出頁抓取多檔分點並寫入 daily_chip。
    """
    ids = list(dict.fromkeys(str(sid).strip() for sid in stock_ids if str(sid).strip()))
    row_floors = {
        str(stock_id): max(1, min(LATEST_SNAPSHOT_MIN_ROWS, int(value or 1)))
        for stock_id, value in (minimum_rows_by_stock or {}).items()
    }
    request_attempt_limit = max(1, min(int(network_attempts or 1), 2))
    initial_workers = max(1, min(int(max_workers or 1), 12))

    row_floor_counts = {
        str(floor): sum(
            1
            for sid in ids
            if row_floors.get(sid, LATEST_SNAPSHOT_MIN_ROWS) == floor
        )
        for floor in range(1, LATEST_SNAPSHOT_MIN_ROWS + 1)
    }
    row_floor_counts = {key: value for key, value in row_floor_counts.items() if value}

    should_probe = False
    if expected_trade_date is not None and ids:
        if probe_before_batch is not None:
            should_probe = bool(probe_before_batch)
        else:
            should_probe = len(ids) >= max(1, int(probe_min_batch_size or 1))

    source_probe: dict[str, Any] | None = None
    fetched_by_stock: dict[str, dict[str, Any]] = {}
    if should_probe and expected_trade_date is not None:
        source_probe, prefetched = _probe_sinotrade_mainforce_with_cache(
            expected_trade_date,
            sentinel_stock_ids=probe_stock_ids,
            candidate_stock_ids=ids,
            trade_date_override=trade_date_override,
            max_workers=min(3, initial_workers),
            network_attempts=request_attempt_limit,
        )
        if not source_probe["ready"]:
            probe_details: list[dict[str, Any]] = []
            for sid in source_probe["sentinels"]:
                res = prefetched.get(sid) or {}
                minimum_rows = row_floors.get(sid, LATEST_SNAPSHOT_MIN_ROWS)
                if res.get("error"):
                    probe_details.append(
                        {
                            "stock_id": sid,
                            "loaded": 0,
                            "error": res["error"],
                            "minimum_rows": minimum_rows,
                            "request_attempts": int(res.get("request_attempts") or 1),
                        }
                    )
                elif res.get("skipped"):
                    probe_details.append(
                        {
                            "stock_id": sid,
                            "loaded": 0,
                            "skipped": res["skipped"],
                            "source_trade_date": res.get("source_trade_date"),
                            "expected_trade_date": res.get("expected_trade_date"),
                            "received_rows": int(res.get("received_rows") or 0),
                            "minimum_rows": minimum_rows,
                            "request_attempts": int(res.get("request_attempts") or 1),
                        }
                    )
            probe_failures = sorted(
                (row for row in probe_details if row.get("error")),
                key=lambda row: str(row.get("stock_id") or ""),
            )
            probe_skipped = sorted(
                (row for row in probe_details if row.get("skipped")),
                key=lambda row: str(row.get("stock_id") or ""),
            )
            probe_retried_stocks = sum(
                1
                for row in prefetched.values()
                if int(row.get("request_attempts") or 1) > 1
            )
            aborted_output: dict[str, Any] = {
                "status": "source_not_ready",
                "aborted_before_batch": True,
                "source_probe": source_probe,
                "probe_source_date_counts": dict(source_probe["observed_date_counts"]),
                "loaded_total": 0,
                "stocks_requested": len(ids),
                "stocks_loaded": 0,
                "min_loaded_rows": 0,
                "minimum_snapshot_rows": LATEST_SNAPSHOT_MIN_ROWS,
                "maximum_network_attempts_per_stock": request_attempt_limit,
                "stocks_retried": probe_retried_stocks,
                "retry_recovered_stocks": 0,
                # An aborted probe persists zero stocks, so every retried sentinel
                # counts as unrecovered to preserve stocks_retried == recovered + failed.
                "retry_failed_stocks": probe_retried_stocks,
                "row_floor_policy": SNAPSHOT_ROW_FLOOR_POLICY,
                "stocks_with_adaptive_floor": sum(
                    1
                    for sid in ids
                    if row_floors.get(sid, LATEST_SNAPSHOT_MIN_ROWS) < LATEST_SNAPSHOT_MIN_ROWS
                ),
                "row_floor_counts": row_floor_counts,
                "full_density_stocks": 0,
                "sparse_valid_stocks": 0,
                "untrusted_default_floor_stocks": sum(
                    1
                    for row in probe_skipped
                    if int(row.get("minimum_rows") or LATEST_SNAPSHOT_MIN_ROWS)
                    >= LATEST_SNAPSHOT_MIN_ROWS
                ),
                "untrusted_adaptive_floor_stocks": sum(
                    1
                    for row in probe_skipped
                    if int(row.get("minimum_rows") or LATEST_SNAPSHOT_MIN_ROWS)
                    < LATEST_SNAPSHOT_MIN_ROWS
                ),
                "stocks_below_required_rows": 0,
                "source_date_counts": {},
                "trade_dates": [],
                "stocks_empty_or_untrusted": len(probe_skipped),
                "skipped_count": len(probe_skipped),
                "skipped": probe_skipped[:50],
                "failed_count": len(probe_failures),
                "failed": probe_failures[:50],
            }
            if include_details:
                aborted_output["items"] = probe_details
            return aborted_output

        # Reuse sentinel fetches already collected during the passing probe.
        id_set = set(ids)
        for sid, res in prefetched.items():
            if sid in id_set:
                fetched_by_stock[sid] = res

    def fetch_batch(batch_ids: list[str], *, workers: int, request_attempt: int) -> list[dict]:
        if not batch_ids:
            return []
        batch_results: list[dict] = []
        with ThreadPoolExecutor(max_workers=max(1, min(int(workers or 1), 12))) as pool:
            futures = [
                pool.submit(
                    _fetch_single_latest_snapshot,
                    sid,
                    request_attempt=request_attempt,
                    expected_trade_date=expected_trade_date,
                    trade_date_override=trade_date_override,
                )
                for sid in batch_ids
            ]
            for future in as_completed(futures):
                batch_results.append(future.result())
        return batch_results

    remaining_ids = [sid for sid in ids if sid not in fetched_by_stock]
    for result in fetch_batch(remaining_ids, workers=initial_workers, request_attempt=1):
        fetched_by_stock[result["stock_id"]] = result
    for request_attempt in range(2, request_attempt_limit + 1):
        retry_ids = sorted(
            sid
            for sid, result in fetched_by_stock.items()
            if result.get("retryable_transport_error")
            and int(result.get("request_attempts") or 1) < request_attempt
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
    fetched = [fetched_by_stock[sid] for sid in ids if sid in fetched_by_stock]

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
        "trade_dates": list(source_date_counts),
        "stocks_empty_or_untrusted": len(skipped),
        "skipped_count": len(skipped),
        "skipped": skipped[:50],
        "failed_count": len(failures),
        "failed": failures[:50],
    }
    if source_probe is not None:
        output["aborted_before_batch"] = False
        output["source_probe"] = source_probe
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
        {"snapshot_date": snapshot_date.isoformat(), "min_rows": threshold},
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
        for i in range(0, len(stock_ids), 500):
            chunk = stock_ids[i : i + 500]
            db.execute(
                delete(DailyChip).where(
                    DailyChip.date == snapshot_date,
                    DailyChip.stock_id.in_(chunk),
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
        def _db_date(value: object) -> date:
            if isinstance(value, datetime):
                return value.date()
            return value if isinstance(value, date) else date.fromisoformat(str(value)[:10])

        start_s = start_date.isoformat()
        end_s = end_date.isoformat()
        for offset in range(0, len(ids), 500):
            chunk = ids[offset : offset + 500]
            placeholders = ",".join(f":sid{i}" for i in range(len(chunk)))
            params = {
                "start": start_s,
                "end": end_s,
                **{f"sid{i}": sid for i, sid in enumerate(chunk)},
            }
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
            trading_pairs.extend((str(row[0]), _db_date(row[1])) for row in trading_rows)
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
            existing.update((str(row[0]), _db_date(row[1])) for row in existing_rows)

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
        except Exception as e:
            return {"stock_id": sid, "date": str(d), "loaded": 0, "error": str(e), "items": []}

    from backend.services.bulk_write import upsert_many

    chip_upsert_sql = """
    INSERT INTO daily_chip(date, stock_id, securities_trader_id, securities_trader, price, buy, sell)
    VALUES(:date, :stock_id, :securities_trader_id, :securities_trader, :price, :buy, :sell)
    ON CONFLICT(date, stock_id, securities_trader_id) DO UPDATE SET
      securities_trader=excluded.securities_trader,
      price=excluded.price,
      buy=excluded.buy,
      sell=excluded.sell
    """
    batch: list[dict] = []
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
            d_iso = res["date"]
            sid = res["stock_id"]
            items_out = res.get("items") or []
            for it in items_out:
                batch.append(
                    {
                        "date": d_iso,
                        "stock_id": sid,
                        "securities_trader_id": it["securities_trader_id"],
                        "securities_trader": it["securities_trader"],
                        "price": None,
                        "buy": int(it["buy"]),
                        "sell": int(it["sell"]),
                    }
                )
            n = len(items_out)
            if len(batch) >= 5000:
                upsert_many(db, chip_upsert_sql, batch, commit=True)
                batch.clear()
            loaded_total += n
            details.append({"stock_id": sid, "date": d_iso, "loaded": n})
    if batch:
        upsert_many(db, chip_upsert_sql, batch, commit=True)
        batch.clear()

    return {
        "loaded_total": loaded_total,
        "days": day_count,
        "stocks": len(ids),
        "tasks_planned": len(tasks),
        "tasks_skipped_existing": len(existing),
        "items": details,
    }
