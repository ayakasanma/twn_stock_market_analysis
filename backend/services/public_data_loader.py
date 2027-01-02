# backend/services/public_data_loader.py
from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, timedelta
from io import StringIO
from typing import Any, Iterable

import pandas as pd
import requests
import urllib3
from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.models import CustodianShareholders, InstitutionalDaily, KLineTechnical

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
logger = logging.getLogger(__name__)

_UA = {"User-Agent": "Mozilla/5.0 (ChipSoftware/1.0)", "Accept": "*/*"}
# Bound concurrent requests to www.tpex.org.tw so 35-day overlap refreshes do
# not trigger self-inflicted timeout bursts on TPEx endpoints.
_TPEX_HTTP_SEMAPHORE = threading.Semaphore(2)

MIN_PROBE_TWSE_KLINE_STOCKS = 500
MIN_PROBE_TPEX_KLINE_STOCKS = 400
MIN_PROBE_TWSE_INSTITUTIONAL_STOCKS = 400
MIN_PROBE_TPEX_INSTITUTIONAL_STOCKS = 300

_KLINE_UPSERT_SQL = """
INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume)
VALUES(:date, :stock_id, :open, :high, :low, :close, :volume)
ON CONFLICT(date, stock_id) DO UPDATE SET
  open=excluded.open,
  high=excluded.high,
  low=excluded.low,
  close=excluded.close,
  volume=excluded.volume
WHERE
  (excluded.open IS NOT NULL AND excluded.high IS NOT NULL
   AND excluded.low IS NOT NULL AND excluded.close IS NOT NULL
   AND excluded.open > 0 AND excluded.high > 0
   AND excluded.low > 0 AND excluded.close > 0
   AND excluded.volume IS NOT NULL AND excluded.volume > 0)
  OR NOT (
    kline_technical.open IS NOT NULL AND kline_technical.high IS NOT NULL
    AND kline_technical.low IS NOT NULL AND kline_technical.close IS NOT NULL
    AND kline_technical.open > 0 AND kline_technical.high > 0
    AND kline_technical.low > 0 AND kline_technical.close > 0
    AND kline_technical.volume IS NOT NULL AND kline_technical.volume > 0
  )
"""

_INSTITUTIONAL_UPSERT_SQL = """
INSERT INTO institutional_daily(date, stock_id, name, buy, sell)
VALUES(:date, :stock_id, :name, :buy, :sell)
ON CONFLICT(date, stock_id, name) DO UPDATE SET
  buy=excluded.buy,
  sell=excluded.sell
"""

_CUSTODIAN_UPSERT_SQL = """
INSERT INTO custodian_shareholders(date, stock_id, holding_shares_level, people, unit, percent)
VALUES(:date, :stock_id, :holding_shares_level, :people, :unit, :percent)
ON CONFLICT(date, stock_id, holding_shares_level) DO UPDATE SET
  people=excluded.people,
  unit=excluded.unit,
  percent=excluded.percent
"""


def _http_get_json_with_retry(
    url: str,
    *,
    params: dict[str, Any] | None = None,
    timeout: int = 25,
    retries: int = 2,
    backoff_seconds: float = 1.5,
    semaphore: threading.Semaphore | None = None,
) -> Any:
    attempts = max(1, int(retries or 1))
    last_exc: Exception | None = None
    for attempt in range(attempts):
        try:
            if semaphore is not None:
                with semaphore:
                    resp = requests.get(
                        url,
                        params=params,
                        headers=_UA,
                        timeout=timeout,
                        verify=False,
                    )
            else:
                resp = requests.get(
                    url,
                    params=params,
                    headers=_UA,
                    timeout=timeout,
                    verify=False,
                )
            raise_for_status = getattr(resp, "raise_for_status", None)
            if callable(raise_for_status):
                raise_for_status()
            return resp.json()
        except (requests.RequestException, ValueError) as exc:
            last_exc = exc
            if attempt + 1 >= attempts:
                raise
            time.sleep(backoff_seconds * (attempt + 1))
    if last_exc is not None:
        raise last_exc
    return None


def _daterange(start: date, end: date, *, skip_weekends: bool = True) -> Iterable[date]:
    cur = start
    while cur <= end:
        if not skip_weekends or cur.weekday() < 5:
            yield cur
        cur += timedelta(days=1)


def _to_int(raw: str | int | float | None) -> int:
    if raw is None:
        return 0
    s = str(raw).strip().replace(",", "")
    if s in {"", "--", "X", "除權息", "除息", "除權", "N/A"}:
        return 0
    try:
        return int(float(s))
    except Exception:
        return 0


def _to_float(raw: str | int | float | None) -> float | None:
    if raw is None:
        return None
    s = str(raw).strip().replace(",", "")
    if s in {"", "--", "X", "除權息", "除息", "除權", "N/A"}:
        return None
    try:
        return float(s)
    except Exception:
        return None


def _shares_to_lots(raw: str | int | float | None) -> int:
    return int(_to_int(raw) / 1000)


def _fetch_twse_daily_ohlcv(d: date, *, extra_stock_ids: set[str] | None = None) -> list[dict]:
    j = _http_get_json_with_retry(
        "https://www.twse.com.tw/exchangeReport/MI_INDEX",
        params={"response": "json", "date": d.strftime("%Y%m%d"), "type": "ALLBUT0999"},
        timeout=25,
        retries=2,
    )
    if not isinstance(j, dict) or j.get("stat") != "OK":
        return []
    tables = j.get("tables") or []
    if len(tables) < 9:
        return []
    rows = tables[8].get("data") or []
    out = []
    for r in rows:
        sid = str(r[0]).strip()
        is_four_digit = sid.isdigit() and len(sid) == 4
        if not is_four_digit and not (extra_stock_ids and sid in extra_stock_ids):
            continue
        out.append(
            {
                "date": d,
                "stock_id": sid,
                "open": _to_float(r[5]),
                "high": _to_float(r[6]),
                "low": _to_float(r[7]),
                "close": _to_float(r[8]),
                # MI_INDEX reports shares; kline_technical stores board lots.
                "volume": _shares_to_lots(r[2]),
            }
        )
    return out


def _fetch_twse_institutional(d: date) -> list[InstitutionalDaily]:
    j = _http_get_json_with_retry(
        "https://www.twse.com.tw/fund/T86",
        params={"response": "json", "date": d.strftime("%Y%m%d"), "selectType": "ALLBUT0999"},
        timeout=25,
        retries=2,
    )
    if not isinstance(j, dict) or j.get("stat") != "OK":
        return []
    rows = j.get("data") or []
    out: list[InstitutionalDaily] = []
    def cell(row: list, idx: int) -> str:
        return row[idx] if idx < len(row) else "0"
    for r in rows:
        sid = str(r[0]).strip()
        if not sid.isdigit() or len(sid) != 4:
            continue
        foreign_buy = _to_int(cell(r, 2)) + _to_int(cell(r, 5))
        foreign_sell = _to_int(cell(r, 3)) + _to_int(cell(r, 6))
        trust_buy = _to_int(cell(r, 8))
        trust_sell = _to_int(cell(r, 9))
        dealer_self_buy = _to_int(cell(r, 12))
        dealer_self_sell = _to_int(cell(r, 13))
        dealer_hedge_buy = _to_int(cell(r, 15))
        dealer_hedge_sell = _to_int(cell(r, 16))
        out.extend(
            [
                InstitutionalDaily(date=d, stock_id=sid, name="Foreign_Investor", buy=foreign_buy, sell=foreign_sell),
                InstitutionalDaily(date=d, stock_id=sid, name="Investment_Trust", buy=trust_buy, sell=trust_sell),
                InstitutionalDaily(date=d, stock_id=sid, name="Dealer_Self", buy=dealer_self_buy, sell=dealer_self_sell),
                InstitutionalDaily(date=d, stock_id=sid, name="Dealer_Hedging", buy=dealer_hedge_buy, sell=dealer_hedge_sell),
            ]
        )
    return out


def _fetch_tpex_institutional(d: date) -> list[InstitutionalDaily]:
    """Fetch TPEx listed-stock institutional detail for one trading date."""
    payload = _http_get_json_with_retry(
        "https://www.tpex.org.tw/www/zh-tw/insti/dailyTrade",
        params={"type": "Daily", "sect": "EW", "date": d.strftime("%Y/%m/%d")},
        timeout=35,
        retries=2,
        semaphore=_TPEX_HTTP_SEMAPHORE,
    )
    if not isinstance(payload, dict):
        return []
    tables = payload.get("tables") or []
    rows = tables[0].get("data") if tables else []
    out: list[InstitutionalDaily] = []

    def cell(row: list, idx: int) -> str:
        return row[idx] if idx < len(row) else "0"

    for row in rows or []:
        sid = str(cell(row, 0)).strip()
        if not sid.isdigit() or len(sid) != 4:
            continue
        out.extend(
            [
                InstitutionalDaily(
                    date=d,
                    stock_id=sid,
                    name="Foreign_Investor",
                    buy=_to_int(cell(row, 8)),
                    sell=_to_int(cell(row, 9)),
                ),
                InstitutionalDaily(
                    date=d,
                    stock_id=sid,
                    name="Investment_Trust",
                    buy=_to_int(cell(row, 11)),
                    sell=_to_int(cell(row, 12)),
                ),
                InstitutionalDaily(
                    date=d,
                    stock_id=sid,
                    name="Dealer_Self",
                    buy=_to_int(cell(row, 14)),
                    sell=_to_int(cell(row, 15)),
                ),
                InstitutionalDaily(
                    date=d,
                    stock_id=sid,
                    name="Dealer_Hedging",
                    buy=_to_int(cell(row, 17)),
                    sell=_to_int(cell(row, 18)),
                ),
            ]
        )
    return out


def _parse_tpex_roc_date(raw: str) -> date | None:
    s = str(raw).strip()
    if len(s) != 7 or not s.isdigit():
        return None
    y = int(s[:3]) + 1911
    m = int(s[3:5])
    dd = int(s[5:7])
    try:
        return date(y, m, dd)
    except ValueError:
        return None


def _fetch_tpex_daily_ohlcv_parsed() -> list[tuple[date, dict]]:
    """Fetch and date-parse raw TPEx OpenAPI daily close quotes with bounded retry."""
    rows: Any = []
    for attempt in range(3):
        try:
            with _TPEX_HTTP_SEMAPHORE:
                resp = requests.get(
                    "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes",
                    headers=_UA,
                    timeout=45,
                    verify=False,
                )
            raise_for_status = getattr(resp, "raise_for_status", None)
            if callable(raise_for_status):
                raise_for_status()
            rows = resp.json()
            if not isinstance(rows, list):
                raise ValueError(f"unexpected TPEx OpenAPI payload type: {type(rows).__name__}")
            break
        except Exception as exc:
            logger.warning("TPEx daily OHLCV fetch failed (attempt %d/3): %s", attempt + 1, exc)
            if attempt == 2:
                return []
            time.sleep(1.5 * (attempt + 1))

    parsed: list[tuple[date, dict]] = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        d = _parse_tpex_roc_date(str(r.get("Date", "")))
        if d is None:
            continue
        parsed.append((d, r))
    return parsed


def _extract_tpex_ohlcv_from_parsed(
    parsed: list[tuple[date, dict]],
    start: date,
    end: date,
    *,
    allow_fallback: bool = True,
) -> list[dict]:
    out: list[dict] = []
    for d, r in parsed:
        if d < start or d > end:
            continue
        sid = str(r.get("SecuritiesCompanyCode", "")).strip()
        if not sid.isdigit() or len(sid) != 4:
            continue
        out.append(
            {
                "date": d,
                "stock_id": sid,
                "open": _to_float(r.get("Open")),
                "high": _to_float(r.get("High")),
                "low": _to_float(r.get("Low")),
                "close": _to_float(r.get("Close")),
                # TPEx OpenAPI reports shares; kline_technical stores board lots.
                "volume": _shares_to_lots(r.get("TradingShares")),
            }
        )
    # 若指定區間剛好沒有資料，回退到「最新可得交易日」（限 end 前 7 日內）
    if allow_fallback and not out and parsed:
        latest = max(d for d, _ in parsed if d <= end) if any(d <= end for d, _ in parsed) else None
        if latest is not None and (end - latest).days <= 7:
            for d, r in parsed:
                if d != latest:
                    continue
                sid = str(r.get("SecuritiesCompanyCode", "")).strip()
                if not sid.isdigit() or len(sid) != 4:
                    continue
                out.append(
                    {
                        "date": d,
                        "stock_id": sid,
                        "open": _to_float(r.get("Open")),
                        "high": _to_float(r.get("High")),
                        "low": _to_float(r.get("Low")),
                        "close": _to_float(r.get("Close")),
                        "volume": _shares_to_lots(r.get("TradingShares")),
                    }
                )
    return out


def _fetch_tpex_daily_ohlcv_range(start: date, end: date) -> list[dict]:
    parsed = _fetch_tpex_daily_ohlcv_parsed()
    return _extract_tpex_ohlcv_from_parsed(parsed, start, end, allow_fallback=True)


def _month_first(d: date) -> date:
    return date(d.year, d.month, 1)


def _next_month(d: date) -> date:
    if d.month == 12:
        return date(d.year + 1, 1, 1)
    return date(d.year, d.month + 1, 1)


def _parse_roc_slash_date(raw: str) -> date | None:
    """例如 115/04/22 -> 2026-04-22"""
    s = str(raw).strip()
    parts = s.split("/")
    if len(parts) != 3:
        return None
    try:
        y = int(parts[0]) + 1911
        m = int(parts[1])
        d = int(parts[2])
        return date(y, m, d)
    except Exception:
        return None


def _fetch_twse_stock_day(stock_id: str, start: date, end: date) -> list[dict]:
    """TWSE 個股月資料（官方 afterTrading/STOCK_DAY）。"""
    out: list[dict] = []
    cur = _month_first(start)
    while cur <= end:
        j = requests.get(
            "https://www.twse.com.tw/rwd/zh/afterTrading/STOCK_DAY",
            params={"date": cur.strftime("%Y%m%d"), "stockNo": stock_id, "response": "json"},
            headers=_UA,
            timeout=25,
            verify=False,
        ).json()
        if (j.get("stat") or "").startswith("OK"):
            for r in (j.get("data") or []):
                d = _parse_roc_slash_date(r[0] if len(r) > 0 else "")
                if d is None or d < start or d > end:
                    continue
                # 成交股數 -> 張（保留既有 DB 規格）
                vol_lots = int(_to_int(r[1] if len(r) > 1 else 0) / 1000)
                out.append(
                    {
                        "date": d,
                        "stock_id": stock_id,
                        "open": _to_float(r[3] if len(r) > 3 else None),
                        "high": _to_float(r[4] if len(r) > 4 else None),
                        "low": _to_float(r[5] if len(r) > 5 else None),
                        "close": _to_float(r[6] if len(r) > 6 else None),
                        "volume": vol_lots,
                    }
                )
        cur = _next_month(cur)
    out.sort(key=lambda x: x["date"])
    return out


def reconcile_stock_kline_from_official(db: Session, stock_id: str, start: date, end: date) -> dict:
    """
    用官方來源對帳單一股票 K 線（TWSE: STOCK_DAY；TPEX: openapi），覆寫指定區間。
    主要用來修正 Yahoo 偶發錯值或微幅偏差。
    """
    sid = str(stock_id).strip()
    if not sid:
        return {"stock_id": sid, "updated": 0, "source": None, "start": str(start), "end": str(end)}

    market_row = db.execute(
        text("SELECT type FROM stock_basic WHERE stock_id=:sid LIMIT 1"),
        {"sid": sid},
    ).fetchone()
    market = str(market_row[0] or "").lower() if market_row else ""

    rows: list[dict]
    source = "twse_stock_day"
    if market == "tpex":
        source = "tpex_openapi"
        rows = [x for x in _fetch_tpex_daily_ohlcv_range(start, end) if x["stock_id"] == sid]
    else:
        rows = _fetch_twse_stock_day(sid, start, end)

    updated = 0
    for x in rows:
        if x["open"] is None or x["high"] is None or x["low"] is None or x["close"] is None:
            continue
        db.merge(
            KLineTechnical(
                date=x["date"],
                stock_id=sid,
                open=float(x["open"]),
                high=float(x["high"]),
                low=float(x["low"]),
                close=float(x["close"]),
                volume=int(x["volume"] or 0),
            )
        )
        updated += 1
    db.commit()
    if updated > 0:
        _recompute_kline_indicators(db, [sid])

    return {
        "stock_id": sid,
        "source": source,
        "updated": updated,
        "start": str(start),
        "end": str(end),
    }


def _recompute_kline_indicators(
    db: Session,
    stock_ids: list[str],
    *,
    since_date: date | None = None,
) -> int:
    from backend.services.bulk_write import upsert_many

    updated = 0
    cutoff_s = since_date.isoformat() if since_date is not None else None
    update_sql = """
    UPDATE kline_technical
    SET kd_k = :kd_k, kd_d = :kd_d,
        boll_upper = :boll_upper, boll_mid = :boll_mid, boll_lower = :boll_lower,
        ma20 = :ma20, ma20_slope_pct = :ma20_slope_pct
    WHERE stock_id = :sid AND date = :d
    """
    batch: list[dict] = []
    for sid in stock_ids:
        rows = db.execute(
            text(
                """
                SELECT date, open, high, low, close, volume, kd_k
                FROM kline_technical
                WHERE stock_id = :sid
                  AND open IS NOT NULL AND high IS NOT NULL
                  AND low IS NOT NULL AND close IS NOT NULL
                  AND volume IS NOT NULL
                  AND open > 0 AND high > 0 AND low > 0 AND close > 0
                  AND volume > 0
                ORDER BY date
                """
            ),
            {"sid": sid},
        ).fetchall()
        if len(rows) < 10:
            continue
        dates = [str(r[0]) for r in rows]
        old_k = [r[6] for r in rows]
        c = pd.Series([r[4] for r in rows], dtype="float64")
        h = pd.Series([r[2] for r in rows], dtype="float64")
        l = pd.Series([r[3] for r in rows], dtype="float64")
        low_9 = l.rolling(9).min()
        high_9 = h.rolling(9).max()
        rsv = (c - low_9) / (high_9 - low_9 + 1e-10) * 100
        kd_k = rsv.ewm(com=2, adjust=False).mean().to_numpy()
        kd_d = pd.Series(kd_k).ewm(com=2, adjust=False).mean().to_numpy()
        ma20_s = c.rolling(20).mean()
        std20_s = c.rolling(20).std()
        boll_mid = ma20_s.to_numpy()
        boll_upper = (ma20_s + 2 * std20_s).to_numpy()
        boll_lower = (ma20_s - 2 * std20_s).to_numpy()
        ma20_prev = ma20_s.shift(1)
        ma20_slope = ((ma20_s - ma20_prev) / (ma20_prev + 1e-10) * 100).to_numpy()

        for d_s, prev_k, k_v, d_v, bu_v, bm_v, bl_v, m_v, sl_v in zip(
            dates,
            old_k,
            kd_k,
            kd_d,
            boll_upper,
            boll_mid,
            boll_lower,
            boll_mid,
            ma20_slope,
        ):
            if cutoff_s is not None and d_s < cutoff_s and prev_k is not None:
                continue
            batch.append(
                {
                    "sid": sid,
                    "d": d_s,
                    "kd_k": None if pd.isna(k_v) else float(k_v),
                    "kd_d": None if pd.isna(d_v) else float(d_v),
                    "boll_upper": None if pd.isna(bu_v) else float(bu_v),
                    "boll_mid": None if pd.isna(bm_v) else float(bm_v),
                    "boll_lower": None if pd.isna(bl_v) else float(bl_v),
                    "ma20": None if pd.isna(m_v) else float(m_v),
                    "ma20_slope_pct": None if pd.isna(sl_v) else float(sl_v),
                }
            )
        if len(batch) >= 8000:
            updated += upsert_many(db, update_sql, batch, commit=True)
            batch.clear()
    if batch:
        updated += upsert_many(db, update_sql, batch, commit=True)
    return updated


def _tracked_etf_ids(db: Session) -> set[str]:
    try:
        rows = db.execute(text("SELECT etf_id FROM etf_basic")).fetchall()
        return {str(r[0]).strip() for r in rows if r and r[0]}
    except Exception:
        return set()


def _is_valid_positive_four_digit_ohlcv(row: dict[str, Any]) -> bool:
    sid = str(row.get("stock_id") or "").strip()
    if not (sid.isdigit() and len(sid) == 4):
        return False
    try:
        o = row.get("open")
        h = row.get("high")
        l = row.get("low")
        c = row.get("close")
        v = row.get("volume")
        return (
            o is not None
            and h is not None
            and l is not None
            and c is not None
            and v is not None
            and float(o) > 0
            and float(h) > 0
            and float(l) > 0
            and float(c) > 0
            and float(v) > 0
        )
    except (TypeError, ValueError):
        return False


def _institutional_orm_to_dicts(rows: Iterable[InstitutionalDaily]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for r in rows:
        out.append(
            {
                "date": r.date.isoformat() if isinstance(r.date, date) else str(r.date),
                "stock_id": r.stock_id,
                "name": r.name,
                "buy": r.buy,
                "sell": r.sell,
            }
        )
    return out


def _probe_market_close_sources_with_cache(
    target_date: date,
    *,
    require_institutional: bool = False,
    check_twse_kline: bool = True,
    check_tpex_kline: bool = True,
    check_twse_institutional: bool | None = None,
    check_tpex_institutional: bool | None = None,
    extra_stock_ids: set[str] | None = None,
    min_twse_kline_stocks: int = MIN_PROBE_TWSE_KLINE_STOCKS,
    min_tpex_kline_stocks: int = MIN_PROBE_TPEX_KLINE_STOCKS,
    min_twse_institutional_stocks: int = MIN_PROBE_TWSE_INSTITUTIONAL_STOCKS,
    min_tpex_institutional_stocks: int = MIN_PROBE_TPEX_INSTITUTIONAL_STOCKS,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Probe TWSE/TPEx target-date publication before launching multi-day batch fetches.

    Returns ``(probe_summary, prefetched)`` so a passing probe's target-date
    payloads can be reused directly in ``load_twse_public_data`` without making
    duplicate HTTP requests.
    """
    target_iso = target_date.isoformat()
    probe_twse_inst = require_institutional if check_twse_institutional is None else bool(check_twse_institutional)
    probe_tpex_inst = require_institutional if check_tpex_institutional is None else bool(check_tpex_institutional)

    sources: dict[str, dict[str, Any]] = {}
    prefetched: dict[str, Any] = {
        "twse_kline": {},
        "twse_institutional": {},
        "tpex_institutional": {},
        "tpex_parsed": None,
    }
    failures: list[str] = []

    if check_twse_kline:
        try:
            twse_rows = _fetch_twse_daily_ohlcv(target_date, extra_stock_ids=extra_stock_ids)
            valid_twse = sum(1 for row in twse_rows if _is_valid_positive_four_digit_ohlcv(row))
            ready_twse = valid_twse >= max(1, int(min_twse_kline_stocks))
            if twse_rows:
                prefetched["twse_kline"][target_date] = twse_rows
            sources["twse_kline"] = {
                "ready": ready_twse,
                "status": "ready" if ready_twse else ("not_published" if valid_twse == 0 else "insufficient_coverage"),
                "target_date": target_iso,
                "valid_stocks": valid_twse,
                "min_required": int(min_twse_kline_stocks),
            }
            if not ready_twse:
                failures.append(
                    f"twse_kline_{sources['twse_kline']['status']}:{valid_twse}/{min_twse_kline_stocks}"
                )
        except Exception as exc:
            sources["twse_kline"] = {
                "ready": False,
                "status": "error",
                "target_date": target_iso,
                "valid_stocks": 0,
                "min_required": int(min_twse_kline_stocks),
                "error": str(exc)[:300],
            }
            failures.append(f"twse_kline_error:{str(exc)[:120]}")

    if check_tpex_kline:
        try:
            parsed = _fetch_tpex_daily_ohlcv_parsed()
            observed_dates = sorted({d.isoformat() for d, _ in parsed})
            latest_tpex = observed_dates[-1] if observed_dates else None
            tpex_target_rows = _extract_tpex_ohlcv_from_parsed(
                parsed,
                target_date,
                target_date,
                allow_fallback=False,
            )
            valid_tpex = sum(1 for row in tpex_target_rows if _is_valid_positive_four_digit_ohlcv(row))
            ready_tpex = valid_tpex >= max(1, int(min_tpex_kline_stocks))
            if parsed:
                prefetched["tpex_parsed"] = parsed
            if ready_tpex:
                tpex_status = "ready"
            elif latest_tpex and latest_tpex < target_iso:
                tpex_status = "stale_date"
            elif not parsed:
                tpex_status = "unavailable"
            else:
                tpex_status = "insufficient_coverage"
            sources["tpex_kline"] = {
                "ready": ready_tpex,
                "status": tpex_status,
                "target_date": target_iso,
                "latest_date": latest_tpex,
                "observed_dates": observed_dates[-5:],
                "valid_stocks": valid_tpex,
                "min_required": int(min_tpex_kline_stocks),
            }
            if not ready_tpex:
                detail = f"latest={latest_tpex}" if latest_tpex else f"{valid_tpex}/{min_tpex_kline_stocks}"
                failures.append(f"tpex_kline_{tpex_status}:{detail}")
        except Exception as exc:
            sources["tpex_kline"] = {
                "ready": False,
                "status": "error",
                "target_date": target_iso,
                "latest_date": None,
                "observed_dates": [],
                "valid_stocks": 0,
                "min_required": int(min_tpex_kline_stocks),
                "error": str(exc)[:300],
            }
            failures.append(f"tpex_kline_error:{str(exc)[:120]}")

    if probe_twse_inst:
        try:
            twse_inst = _institutional_orm_to_dicts(_fetch_twse_institutional(target_date))
            twse_inst_stocks = len({row["stock_id"] for row in twse_inst})
            ready_twse_inst = twse_inst_stocks >= max(1, int(min_twse_institutional_stocks))
            if twse_inst:
                prefetched["twse_institutional"][target_date] = twse_inst
            sources["twse_institutional"] = {
                "ready": ready_twse_inst,
                "status": "ready" if ready_twse_inst else ("not_published" if twse_inst_stocks == 0 else "insufficient_coverage"),
                "target_date": target_iso,
                "stocks": twse_inst_stocks,
                "min_required": int(min_twse_institutional_stocks),
            }
            if not ready_twse_inst:
                failures.append(
                    f"twse_institutional_{sources['twse_institutional']['status']}:{twse_inst_stocks}/{min_twse_institutional_stocks}"
                )
        except Exception as exc:
            sources["twse_institutional"] = {
                "ready": False,
                "status": "error",
                "target_date": target_iso,
                "stocks": 0,
                "min_required": int(min_twse_institutional_stocks),
                "error": str(exc)[:300],
            }
            failures.append(f"twse_institutional_error:{str(exc)[:120]}")

    if probe_tpex_inst:
        try:
            tpex_inst = _institutional_orm_to_dicts(_fetch_tpex_institutional(target_date))
            tpex_inst_stocks = len({row["stock_id"] for row in tpex_inst})
            ready_tpex_inst = tpex_inst_stocks >= max(1, int(min_tpex_institutional_stocks))
            if tpex_inst:
                prefetched["tpex_institutional"][target_date] = tpex_inst
            sources["tpex_institutional"] = {
                "ready": ready_tpex_inst,
                "status": "ready" if ready_tpex_inst else ("not_published" if tpex_inst_stocks == 0 else "insufficient_coverage"),
                "target_date": target_iso,
                "stocks": tpex_inst_stocks,
                "min_required": int(min_tpex_institutional_stocks),
            }
            if not ready_tpex_inst:
                failures.append(
                    f"tpex_institutional_{sources['tpex_institutional']['status']}:{tpex_inst_stocks}/{min_tpex_institutional_stocks}"
                )
        except Exception as exc:
            sources["tpex_institutional"] = {
                "ready": False,
                "status": "error",
                "target_date": target_iso,
                "stocks": 0,
                "min_required": int(min_tpex_institutional_stocks),
                "error": str(exc)[:300],
            }
            failures.append(f"tpex_institutional_error:{str(exc)[:120]}")

    overall_ready = all(info.get("ready") for info in sources.values()) if sources else True
    summary = {
        "ready": overall_ready,
        "target_date": target_iso,
        "reason": "ready" if overall_ready else (failures[0] if failures else "source_not_ready"),
        "failures": failures,
        "sources": sources,
    }
    return summary, prefetched


def probe_market_close_sources(
    target_date: date,
    *,
    require_institutional: bool = False,
    check_twse_kline: bool = True,
    check_tpex_kline: bool = True,
    check_twse_institutional: bool | None = None,
    check_tpex_institutional: bool | None = None,
    extra_stock_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Probe TWSE/TPEx target-date publication without persisting to SQLite."""
    summary, _ = _probe_market_close_sources_with_cache(
        target_date,
        require_institutional=require_institutional,
        check_twse_kline=check_twse_kline,
        check_tpex_kline=check_tpex_kline,
        check_twse_institutional=check_twse_institutional,
        check_tpex_institutional=check_tpex_institutional,
        extra_stock_ids=extra_stock_ids,
    )
    return summary


def _fetch_twse_day_bundle(
    d: date,
    *,
    extra_stock_ids: set[str] | None = None,
) -> tuple[date, list[dict], list[dict]]:
    """單日抓取 TWSE K 線與上市/上櫃法人，回傳純 dict。"""
    try:
        ohlcv = _fetch_twse_daily_ohlcv(d, extra_stock_ids=extra_stock_ids)
    except Exception as exc:
        logger.warning("TWSE daily OHLCV fetch failed for %s: %s", d, exc)
        ohlcv = []
    # 法人部分另外包一份 dict（避免把 ORM 物件帶出執行緒）
    inst_rows: list[dict] = []
    try:
        inst_rows.extend(_institutional_orm_to_dicts(_fetch_twse_institutional(d)))
    except Exception as exc:
        logger.warning("TWSE institutional fetch failed for %s: %s", d, exc)
    try:
        inst_rows.extend(_institutional_orm_to_dicts(_fetch_tpex_institutional(d)))
    except Exception as exc:
        logger.warning("TPEx institutional fetch failed for %s: %s", d, exc)
    return d, ohlcv, inst_rows


def _fetch_twse_day_bundle_selective(
    d: date,
    *,
    extra_stock_ids: set[str] | None = None,
    fetch_twse_kline: bool = True,
    fetch_twse_institutional: bool = True,
    fetch_tpex_institutional: bool = True,
    prefetched_kline: list[dict] | None = None,
    prefetched_twse_inst: list[dict] | None = None,
    prefetched_tpex_inst: list[dict] | None = None,
) -> tuple[date, list[dict], list[dict]]:
    if prefetched_kline is not None:
        ohlcv = list(prefetched_kline)
    elif fetch_twse_kline:
        try:
            ohlcv = _fetch_twse_daily_ohlcv(d, extra_stock_ids=extra_stock_ids)
        except Exception as exc:
            logger.warning("TWSE daily OHLCV fetch failed for %s: %s", d, exc)
            ohlcv = []
    else:
        ohlcv = []

    inst_rows: list[dict] = []
    if prefetched_twse_inst is not None:
        inst_rows.extend(prefetched_twse_inst)
    elif fetch_twse_institutional:
        try:
            inst_rows.extend(_institutional_orm_to_dicts(_fetch_twse_institutional(d)))
        except Exception as exc:
            logger.warning("TWSE institutional fetch failed for %s: %s", d, exc)

    if prefetched_tpex_inst is not None:
        inst_rows.extend(prefetched_tpex_inst)
    elif fetch_tpex_institutional:
        try:
            inst_rows.extend(_institutional_orm_to_dicts(_fetch_tpex_institutional(d)))
        except Exception as exc:
            logger.warning("TPEx institutional fetch failed for %s: %s", d, exc)

    return d, ohlcv, inst_rows


def load_twse_public_data(
    db: Session,
    start: date,
    end: date,
    max_workers: int = 6,
    *,
    fetch_twse_kline: bool = True,
    fetch_tpex_kline: bool = True,
    fetch_twse_institutional: bool = True,
    fetch_tpex_institutional: bool = True,
    prefetched_twse_kline: dict[date, list[dict]] | None = None,
    prefetched_twse_institutional: dict[date, list[dict]] | None = None,
    prefetched_tpex_institutional: dict[date, list[dict]] | None = None,
    prefetched_tpex_parsed: list[tuple[date, dict]] | None = None,
) -> dict:
    from backend.services.bulk_write import upsert_many

    kline_upsert = 0
    inst_upsert = 0
    touched: set[str] = set()
    mutated_dates: set[date] = set()
    days = list(_daterange(start, end, skip_weekends=True))
    extra_etf_ids = _tracked_etf_ids(db) if fetch_twse_kline else set()
    end_iso = end.isoformat()
    pref_kline = prefetched_twse_kline or {}
    pref_twse_inst = prefetched_twse_institutional or {}
    pref_tpex_inst = prefetched_tpex_institutional or {}

    need_day_bundles = bool(
        days
        and (
            fetch_twse_kline
            or fetch_twse_institutional
            or fetch_tpex_institutional
            or pref_kline
            or pref_twse_inst
            or pref_tpex_inst
        )
    )
    use_default_bundle = bool(fetch_twse_kline and fetch_twse_institutional and fetch_tpex_institutional)

    # 並行抓取每日資料，再在主執行緒序列化寫入 DB
    bundles: list[tuple[date, list[dict], list[dict]]] = []
    if need_day_bundles:
        with ThreadPoolExecutor(max_workers=max(1, min(max_workers, 8))) as pool:
            futures = []
            for d in days:
                has_prefetched = (
                    d in pref_kline or d in pref_twse_inst or d in pref_tpex_inst
                )
                if use_default_bundle and not has_prefetched:
                    futures.append(
                        pool.submit(
                            _fetch_twse_day_bundle,
                            d,
                            extra_stock_ids=extra_etf_ids or None,
                        )
                    )
                else:
                    futures.append(
                        pool.submit(
                            _fetch_twse_day_bundle_selective,
                            d,
                            extra_stock_ids=extra_etf_ids or None,
                            fetch_twse_kline=fetch_twse_kline,
                            fetch_twse_institutional=fetch_twse_institutional,
                            fetch_tpex_institutional=fetch_tpex_institutional,
                            prefetched_kline=pref_kline.get(d),
                            prefetched_twse_inst=pref_twse_inst.get(d),
                            prefetched_tpex_inst=pref_tpex_inst.get(d),
                        )
                    )
            for fut in as_completed(futures):
                try:
                    bundles.append(fut.result())
                except Exception as exc:
                    logger.warning("TWSE day bundle worker failed: %s", exc)
                    continue

    bundles.sort(key=lambda t: t[0])
    kline_batch: list[dict] = []
    inst_batch: list[dict] = []
    target_twse_kline_stocks: set[str] = set()
    target_inst_stocks: set[str] = set()
    for d, ohlcv, inst in bundles:
        for x in ohlcv:
            touched.add(x["stock_id"])
            row_date = x["date"]
            if isinstance(row_date, date):
                mutated_dates.add(row_date)
                d_iso = row_date.isoformat()
            else:
                d_iso = str(row_date)[:10]
            if d_iso == end_iso and _is_valid_positive_four_digit_ohlcv(x):
                target_twse_kline_stocks.add(str(x["stock_id"]).strip())
            kline_batch.append(
                {
                    "date": d_iso,
                    "stock_id": x["stock_id"],
                    "open": x["open"],
                    "high": x["high"],
                    "low": x["low"],
                    "close": x["close"],
                    "volume": x["volume"],
                }
            )
            kline_upsert += 1
        for row in inst:
            touched.add(row["stock_id"])
            row_d = row["date"]
            if isinstance(row_d, date):
                mutated_dates.add(row_d)
                d_iso = row_d.isoformat()
            else:
                d_iso = str(row_d)[:10]
                try:
                    mutated_dates.add(date.fromisoformat(d_iso))
                except ValueError:
                    pass
            if d_iso == end_iso:
                sid_s = str(row["stock_id"]).strip()
                if sid_s.isdigit() and len(sid_s) == 4:
                    target_inst_stocks.add(sid_s)
            inst_batch.append(
                {
                    "date": d_iso,
                    "stock_id": row["stock_id"],
                    "name": row["name"],
                    "buy": row["buy"],
                    "sell": row["sell"],
                }
            )
            inst_upsert += 1
        if len(kline_batch) >= 10000:
            upsert_many(db, _KLINE_UPSERT_SQL, kline_batch, commit=True)
            kline_batch.clear()
        if len(inst_batch) >= 15000:
            upsert_many(db, _INSTITUTIONAL_UPSERT_SQL, inst_batch, commit=True)
            inst_batch.clear()

    if kline_batch:
        upsert_many(db, _KLINE_UPSERT_SQL, kline_batch, commit=True)
        kline_batch.clear()
    if inst_batch:
        upsert_many(db, _INSTITUTIONAL_UPSERT_SQL, inst_batch, commit=True)
        inst_batch.clear()

    # TPEX 公開歷史日線（不含法人）
    tpex_ohlcv: list[dict] = []
    if prefetched_tpex_parsed is not None and fetch_tpex_kline:
        tpex_ohlcv = _extract_tpex_ohlcv_from_parsed(
            prefetched_tpex_parsed,
            start,
            end,
            allow_fallback=True,
        )
    elif fetch_tpex_kline:
        tpex_ohlcv = _fetch_tpex_daily_ohlcv_range(start, end)
    tpex_batch: list[dict] = []
    tpex_dates_seen: set[str] = set()
    target_tpex_kline_stocks: set[str] = set()
    for x in tpex_ohlcv:
        touched.add(x["stock_id"])
        row_date = x["date"]
        if isinstance(row_date, date):
            mutated_dates.add(row_date)
            d_iso = row_date.isoformat()
        else:
            d_iso = str(row_date)[:10]
            try:
                mutated_dates.add(date.fromisoformat(d_iso))
            except ValueError:
                pass
        tpex_dates_seen.add(d_iso)
        if d_iso == end_iso and _is_valid_positive_four_digit_ohlcv(x):
            target_tpex_kline_stocks.add(str(x["stock_id"]).strip())
        tpex_batch.append(
            {
                "date": d_iso,
                "stock_id": x["stock_id"],
                "open": x["open"],
                "high": x["high"],
                "low": x["low"],
                "close": x["close"],
                "volume": x["volume"],
            }
        )
    tpex_upsert = len(tpex_batch)
    if tpex_batch:
        upsert_many(db, _KLINE_UPSERT_SQL, tpex_batch, commit=True)

    inv_start = min(mutated_dates) if mutated_dates else start
    inv_end = max(mutated_dates) if mutated_dates else end
    since_cutoff = min(start, inv_start) - timedelta(days=90)
    ind_updated = _recompute_kline_indicators(
        db,
        sorted(touched),
        since_date=since_cutoff,
    )
    if inst_upsert > 0 or kline_upsert > 0 or tpex_upsert > 0:
        try:
            from backend.services.screen_cache import invalidate_range

            # Invalidate the inclusive union of requested and actually mutated
            # dates (including any TPEx fallback date earlier than `start`).
            invalidate_range(db, min(start, inv_start), max(end, inv_end))
        except Exception as exc:
            logger.warning("Failed to invalidate screen cache range: %s", exc)
    return {
        "kline_upserted": kline_upsert,
        "kline_tpex_upserted": tpex_upsert,
        "institutional_upserted": inst_upsert,
        "indicator_rows_updated": ind_updated,
        "stocks_touched": len(touched),
        "tpex_latest_date": max(tpex_dates_seen) if tpex_dates_seen else None,
        "target_twse_kline_stocks": len(target_twse_kline_stocks),
        "target_tpex_kline_stocks": len(target_tpex_kline_stocks),
        "target_institutional_stocks_fetched": len(target_inst_stocks),
        "start": str(start),
        "end": str(end),
    }


# --- TDCC 集保戶股權分散開放資料（每週五更新一次） ---
TDCC_CUSTODIAN_URLS: tuple[str, ...] = (
    "https://opendata.tdcc.com.tw/getOD.ashx?id=1-5",
    "https://smart.tdcc.com.tw/opendata/getOD.ashx?id=1-5",
)


def _parse_tdcc_custodian_csv(text_csv: str) -> list[dict]:
    import csv as _csv

    cleaned = text_csv.lstrip("\ufeff")
    if not cleaned.strip():
        return []
    reader = _csv.DictReader(StringIO(cleaned))
    if not reader.fieldnames:
        return []
    header_map = {str(c).strip(): c for c in reader.fieldnames if c is not None}
    required = ("資料日期", "證券代號", "持股分級", "人數", "股數", "占集保庫存數比例%")
    if not all(col in header_map for col in required):
        return []
    date_col = header_map["資料日期"]
    sid_col = header_map["證券代號"]
    lvl_col = header_map["持股分級"]
    ppl_col = header_map["人數"]
    shr_col = header_map["股數"]
    pct_col = header_map["占集保庫存數比例%"]

    records: list[dict] = []
    for row in reader:
        try:
            d_raw = str(row.get(date_col) or "").strip()
            if len(d_raw) != 8 or not d_raw.isdigit():
                continue
            d = date(int(d_raw[:4]), int(d_raw[4:6]), int(d_raw[6:8]))
            sid = str(row.get(sid_col) or "").strip()
            if not sid.isdigit() or len(sid) < 4:
                continue
            records.append(
                {
                    "date": d,
                    "stock_id": sid,
                    "level": str(row.get(lvl_col) or "").strip(),
                    "people": _to_int(row.get(ppl_col)),
                    "shares": _to_int(row.get(shr_col)),
                    "percent": _to_float(row.get(pct_col)) or 0.0,
                }
            )
        except Exception:
            continue
    return records


def _fetch_tdcc_custodian_csv() -> list[dict]:
    errors: list[str] = []
    for url in TDCC_CUSTODIAN_URLS:
        try:
            try:
                r = requests.get(
                    url,
                    headers=_UA,
                    timeout=(10, 45),
                    verify=True,
                    allow_redirects=True,
                )
            except requests.exceptions.SSLError:
                r = requests.get(
                    url,
                    headers=_UA,
                    timeout=(10, 45),
                    verify=False,
                    allow_redirects=True,
                )
            r.raise_for_status()
            r.encoding = "utf-8"
            records = _parse_tdcc_custodian_csv(r.text)
            if records:
                return records
            errors.append(f"{url}: empty_or_invalid_csv")
        except Exception as exc:
            errors.append(f"{url}: {exc}")
    raise RuntimeError("TDCC custodian CSV unavailable: " + "; ".join(errors))


def load_custodian_tdcc(db: Session) -> dict:
    """抓取集保中心最新一週股權分散表，匯入 custodian_shareholders。"""
    from backend.services.bulk_write import upsert_many

    records = _fetch_tdcc_custodian_csv()
    if not records:
        return {"upserted": 0, "stocks": 0, "dates": []}
    dates_seen: set[date] = set()
    stocks: set[str] = set()
    batch: list[dict] = []
    for rec in records:
        dates_seen.add(rec["date"])
        stocks.add(rec["stock_id"])
        batch.append(
            {
                "date": rec["date"].isoformat() if isinstance(rec["date"], date) else str(rec["date"]),
                "stock_id": rec["stock_id"],
                "holding_shares_level": rec["level"],
                "people": rec["people"],
                "unit": rec["shares"],
                "percent": rec["percent"],
            }
        )
    inserted = upsert_many(db, _CUSTODIAN_UPSERT_SQL, batch, commit=True)
    return {
        "upserted": inserted,
        "stocks": len(stocks),
        "dates": sorted(str(d) for d in dates_seen),
    }


def delete_kline_before(db: Session, cutoff: date) -> int:
    """刪除指定日期之前的 K 線與法人資料，避免不連續 gap。"""
    cutoff_s = cutoff.isoformat() if isinstance(cutoff, date) else str(cutoff)
    res1 = db.execute(text("DELETE FROM kline_technical WHERE date < :d"), {"d": cutoff_s})
    res2 = db.execute(text("DELETE FROM institutional_daily WHERE date < :d"), {"d": cutoff_s})
    db.commit()
    return (res1.rowcount or 0) + (res2.rowcount or 0)


# --- TDCC 個股歷史（每週）爬取：提供過去 104 週股權分散表 ---
_TDCC_BASE = "https://www.tdcc.com.tw"
_TDCC_QRY_URL = f"{_TDCC_BASE}/portal/zh/smWeb/qryStock"


def _tdcc_prepare_session() -> tuple[requests.Session, str, str, list[str]]:
    """拿取 TDCC 查詢頁 session / SYNCHRONIZER_TOKEN / 可用日期清單。"""
    import re as _re
    h = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0) AppleWebKit/537.36 Chrome/124 Safari/537.36",
        "Accept-Language": "zh-TW,zh;q=0.9",
        "Referer": _TDCC_QRY_URL,
    }
    sess = requests.Session()
    r = sess.get(_TDCC_QRY_URL, headers=h, timeout=25, verify=False)
    token_m = _re.search(r'<input[^>]*name="SYNCHRONIZER_TOKEN"[^>]*value="([^"]*)"', r.text)
    uri_m = _re.search(r'<input[^>]*name="SYNCHRONIZER_URI"[^>]*value="([^"]*)"', r.text)
    token = token_m.group(1) if token_m else ""
    uri = uri_m.group(1) if uri_m else "/portal/zh/smWeb/qryStock"
    date_sel = _re.search(r'<select[^>]*name="scaDate"[^>]*>([\s\S]*?)</select>', r.text)
    dates: list[str] = []
    if date_sel:
        dates = _re.findall(r'<option[^>]*value="(\d{8})"', date_sel.group(1))
    return sess, token, uri, dates


def _tdcc_parse_stock_table(html: str) -> list[dict]:
    """從查詢結果 HTML 解析各 level；合計行無論原始 level 為 16 或 17，一律正規化為 '17'。"""
    import re as _re
    idx = html.find("持股/單位數分級")
    if idx < 0:
        return []
    after = html[idx:]
    tbl_match = _re.search(r'([\s\S]*?</table>)', after)
    if not tbl_match:
        return []
    tbl = tbl_match.group(1)
    rows = _re.findall(r"<tr>([\s\S]*?)</tr>", tbl)
    out: list[dict] = []
    for tr in rows:
        tds = _re.findall(r"<td[^>]*>([\s\S]*?)</td>", tr)
        if len(tds) < 5:
            continue
        def clean(s: str) -> str:
            return _re.sub(r"<[^>]+>", "", s).replace(",", "").replace("\u3000", "").strip()
        lvl = clean(tds[0])
        label = clean(tds[1])
        people = clean(tds[2])
        units = clean(tds[3])
        pct = clean(tds[4])
        if not lvl.isdigit():
            continue
        # 合計一律正規化為 '17'
        if "合計" in label:
            lvl_norm = "17"
        else:
            lvl_norm = lvl
        try:
            out.append(
                {
                    "level": lvl_norm,
                    "label": label,
                    "people": int(people) if people.replace("-", "").isdigit() else _to_int(people),
                    "shares": _to_int(units),
                    "percent": _to_float(pct) or 0.0,
                }
            )
        except Exception:
            continue
    return out


def _tdcc_query_one(stock_id: str, sca_date: str) -> list[dict]:
    """每次查詢建立獨立 session（含新的 SYNCHRONIZER_TOKEN，因為是單次使用）。"""
    import re as _re
    h = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0) AppleWebKit/537.36 Chrome/124 Safari/537.36",
        "Accept-Language": "zh-TW,zh;q=0.9",
        "Referer": _TDCC_QRY_URL,
    }
    sess = requests.Session()
    try:
        r0 = sess.get(_TDCC_QRY_URL, headers=h, timeout=25, verify=False)
    except Exception:
        return []
    token_m = _re.search(r'<input[^>]*name="SYNCHRONIZER_TOKEN"[^>]*value="([^"]*)"', r0.text)
    uri_m = _re.search(r'<input[^>]*name="SYNCHRONIZER_URI"[^>]*value="([^"]*)"', r0.text)
    token = token_m.group(1) if token_m else ""
    uri = uri_m.group(1) if uri_m else "/portal/zh/smWeb/qryStock"
    data = {
        "SYNCHRONIZER_TOKEN": token,
        "SYNCHRONIZER_URI": uri,
        "method": "submit",
        "firDate": sca_date,
        "scaDate": sca_date,
        "sqlMethod": "StockNo",
        "stockNo": stock_id,
        "stockName": "",
        "StockNo": stock_id,
        "radioStockNo": "StockNo",
        "REQ_OPR": "SELECT",
    }
    h2 = dict(h)
    h2["Origin"] = _TDCC_BASE
    try:
        r = sess.post(_TDCC_QRY_URL, data=data, headers=h2, timeout=30, verify=False)
    except Exception:
        return []
    if r.status_code != 200:
        return []
    return _tdcc_parse_stock_table(r.text)


def load_custodian_tdcc_history(
    db: Session,
    stock_ids: list[str],
    weeks: int = 4,
    max_workers: int = 4,
) -> dict:
    """對指定股票清單，從 TDCC 個股查詢頁抓取最近 N 週股權分散表並寫入 DB。"""
    _, _, _, dates_all = _tdcc_prepare_session()
    dates = dates_all[: max(1, min(weeks, len(dates_all)))]
    stock_ids = [s for s in {s.strip() for s in stock_ids} if s and s.isdigit()]

    # 每個 job 拿一個 stock * date
    jobs = [(sid, d) for sid in stock_ids for d in dates]
    inserted = 0
    failed = 0
    touched: set[str] = set()

    lock_rows: list[tuple[str, str, list[dict]]] = []

    def worker(job: tuple[str, str]) -> tuple[str, str, list[dict]]:
        sid, d = job
        try:
            rows = _tdcc_query_one(sid, d)
            return sid, d, rows
        except Exception:
            return sid, d, []

    with ThreadPoolExecutor(max_workers=max(1, min(max_workers, 6))) as pool:
        futures = [pool.submit(worker, j) for j in jobs]
        for fut in as_completed(futures):
            sid, d, rows = fut.result()
            if not rows:
                failed += 1
                continue
            lock_rows.append((sid, d, rows))

    # 序列化寫入 DB
    for sid, d_str, rows in lock_rows:
        try:
            dt = date(int(d_str[:4]), int(d_str[4:6]), int(d_str[6:8]))
        except Exception:
            continue
        for rec in rows:
            db.merge(
                CustodianShareholders(
                    date=dt,
                    stock_id=sid,
                    holding_shares_level=rec["level"],
                    people=rec["people"],
                    unit=rec["shares"],
                    percent=rec["percent"],
                )
            )
            inserted += 1
            touched.add(sid)
        db.commit()

    return {
        "upserted": inserted,
        "stocks": len(touched),
        "dates_used": dates,
        "failed_jobs": failed,
        "total_jobs": len(jobs),
    }


# ============================================================
# Yahoo Finance 日線載入（沒有嚴格 rate limit，可一次抓多年）
# 端點：https://query1.finance.yahoo.com/v8/finance/chart/{sym}?period1=..&period2=..&interval=1d
# 符號：上市 .TW  /  上櫃 .TWO
# ============================================================
_YAHOO_CHART = "https://query1.finance.yahoo.com/v8/finance/chart/{sym}"


def _yahoo_symbols(stock_id: str, market_hint: str | None = None) -> list[str]:
    """依已知市場（twse/tpex）決定符號順序；若未知則依次嘗試 .TW 再 .TWO。"""
    m = (market_hint or "").lower()
    if m == "tpex":
        return [f"{stock_id}.TWO", f"{stock_id}.TW"]
    if m == "twse":
        return [f"{stock_id}.TW", f"{stock_id}.TWO"]
    return [f"{stock_id}.TW", f"{stock_id}.TWO"]


def _sanitize_yahoo_spikes(rows: list[dict], spike_ratio: float = 1.40) -> list[dict]:
    """
    過濾 Yahoo 偶發的「還原前後混合假 bar」：
    - 當日 open/close/low 都 >= 前一日 close * spike_ratio
    - 且 次一日 close/open 幾乎未跟隨（< prev_close * 1.15 或 > prev_close * 0.85）
    代表這根 K 是孤立尖峰/孤立深谷，直接剔除。
    台股單日漲跌停 10%，除權息或合併拆股最多 ~20%，因此 40% 作門檻不會誤殺真實行情。
    """
    if len(rows) < 3:
        return rows
    rows_sorted = sorted(rows, key=lambda r: r["date"])
    keep: list[dict] = []
    for i, r in enumerate(rows_sorted):
        if i == 0 or i == len(rows_sorted) - 1:
            keep.append(r)
            continue
        prev_close = rows_sorted[i - 1]["close"]
        next_close = rows_sorted[i + 1]["close"]
        if not prev_close or prev_close <= 0 or not next_close or next_close <= 0:
            keep.append(r)
            continue
        o, h, l, c = r["open"], r["high"], r["low"], r["close"]
        # 向上孤立尖峰
        spike_up = (
            l >= prev_close * spike_ratio
            and o >= prev_close * spike_ratio
            and c >= prev_close * spike_ratio
            and next_close <= prev_close * 1.15
        )
        # 向下孤立深谷
        spike_down = (
            h <= prev_close / spike_ratio
            and o <= prev_close / spike_ratio
            and c <= prev_close / spike_ratio
            and next_close >= prev_close * 0.85
        )
        if spike_up or spike_down:
            continue
        keep.append(r)
    return keep


def _fetch_yahoo_kline(stock_id: str, start: date, end: date, market_hint: str | None = None) -> list[dict]:
    """抓取 Yahoo Finance 日線。回傳 [{date, stock_id, open, high, low, close, volume(張)}]"""
    import time as _t

    period1 = int(_t.mktime(start.timetuple()))
    period2 = int(_t.mktime(end.timetuple())) + 86400
    for sym in _yahoo_symbols(stock_id, market_hint):
        try:
            r = requests.get(
                _YAHOO_CHART.format(sym=sym),
                params={"period1": period1, "period2": period2, "interval": "1d", "events": "history"},
                headers=_UA,
                timeout=25,
                verify=False,
            )
            if r.status_code != 200:
                continue
            data = r.json()
            res = (data.get("chart") or {}).get("result")
            if not res:
                continue
            res0 = res[0]
            ts_list = res0.get("timestamp") or []
            ind = (res0.get("indicators") or {}).get("quote") or [{}]
            q = ind[0] if ind else {}
            opens = q.get("open") or []
            highs = q.get("high") or []
            lows = q.get("low") or []
            closes = q.get("close") or []
            vols = q.get("volume") or []
            rows: list[dict] = []
            for i, ts in enumerate(ts_list):
                if i >= len(closes):
                    break
                o, h, l, c = opens[i], highs[i], lows[i], closes[i]
                if c is None or o is None or h is None or l is None:
                    continue
                d = date.fromtimestamp(ts)
                v = vols[i] if i < len(vols) else 0
                # Yahoo 回傳股數；換算為 張（1 張 = 1000 股）
                vol_lots = int((v or 0) / 1000)
                rows.append(
                    {
                        "date": d,
                        "stock_id": stock_id,
                        "open": float(o),
                        "high": float(h),
                        "low": float(l),
                        "close": float(c),
                        "volume": vol_lots,
                    }
                )
            if rows:
                return _sanitize_yahoo_spikes(rows)
        except Exception:
            continue
    return []


def load_yahoo_kline(
    db: Session,
    stock_ids: list[str],
    start: date,
    end: date,
    max_workers: int = 10,
    batch_commit: int = 50,
) -> dict:
    """用 Yahoo Finance 補齊日線 K（不含法人）。
    - stock_ids：股票代號清單（若空，則依 stock_basic 全部抓）
    - start/end：日期範圍（含）
    - max_workers：並行抓取數
    回傳統計資訊。
    """
    # 從 stock_basic 取市場別提示
    market_map: dict[str, str] = {}
    rows = db.execute(text("SELECT stock_id, type FROM stock_basic")).fetchall()
    for r in rows:
        sid = str(r[0]).strip() if r[0] else ""
        if sid:
            market_map[sid] = str(r[1] or "").lower()
    if not stock_ids:
        stock_ids = list(market_map.keys())
    stock_ids = [s for s in (x.strip() for x in stock_ids) if s]

    total_rows = 0
    touched: set[str] = set()
    failed: list[str] = []

    def _job(sid: str):
        hint = market_map.get(sid)
        return sid, _fetch_yahoo_kline(sid, start, end, market_hint=hint)

    pending_commit = 0
    with ThreadPoolExecutor(max_workers=max(1, min(max_workers, 16))) as pool:
        futs = [pool.submit(_job, sid) for sid in stock_ids]
        for fut in as_completed(futs):
            try:
                sid, klines = fut.result()
            except Exception:
                continue
            if not klines:
                failed.append(sid)
                continue
            for x in klines:
                db.merge(
                    KLineTechnical(
                        date=x["date"],
                        stock_id=x["stock_id"],
                        open=x["open"],
                        high=x["high"],
                        low=x["low"],
                        close=x["close"],
                        volume=x["volume"],
                    )
                )
                total_rows += 1
            touched.add(sid)
            pending_commit += 1
            if pending_commit >= batch_commit:
                db.commit()
                pending_commit = 0
    if pending_commit:
        db.commit()

    ind_updated = _recompute_kline_indicators(db, sorted(touched))
    return {
        "kline_upserted": total_rows,
        "indicator_rows_updated": ind_updated,
        "stocks_touched": len(touched),
        "stocks_failed": len(failed),
        "failed_sample": failed[:20],
        "start": str(start),
        "end": str(end),
    }


def clean_kline_spikes(db: Session, spike_ratio: float = 1.40, dry_run: bool = False) -> dict:
    """
    掃描 kline_technical，清除孤立 spike bar（資料源還原價切換造成的假 bar）。
    規則：單日 open/close/low 都 >= 前一日 close * spike_ratio 且次日 close 未跟隨（<= 1.15 倍）；
          或單日 open/close/high 都 <= 前一日 close / spike_ratio 且次日 close 恢復（>= 0.85 倍）。
    dry_run=True 只回報不刪除。
    用 SQL LAG/LEAD 一次完成，不依序掃每檔。
    """
    up_next = 1.15
    down_next = 0.85
    sql = text(
        f"""
        WITH ord AS (
            SELECT
                stock_id, date, open, high, low, close,
                LAG(close)  OVER (PARTITION BY stock_id ORDER BY date) AS prev_close,
                LEAD(close) OVER (PARTITION BY stock_id ORDER BY date) AS next_close
            FROM kline_technical
        )
        SELECT stock_id, date, prev_close, close, next_close, open, high, low
        FROM ord
        WHERE prev_close IS NOT NULL
          AND next_close IS NOT NULL
          AND prev_close > 0
          AND next_close > 0
          AND (
              (
                  low  >= prev_close * :up AND
                  open >= prev_close * :up AND
                  close >= prev_close * :up AND
                  next_close <= prev_close * :upn
              )
              OR
              (
                  high <= prev_close / :up AND
                  open <= prev_close / :up AND
                  close <= prev_close / :up AND
                  next_close >= prev_close * :dn
              )
          )
        ORDER BY stock_id, date
        """
    )
    rows = db.execute(sql, {"up": spike_ratio, "upn": up_next, "dn": down_next}).fetchall()
    found = [(str(r[0]), r[1], float(r[2]), float(r[3]), float(r[4])) for r in rows]

    total_stocks = db.execute(
        text("SELECT COUNT(DISTINCT stock_id) FROM kline_technical")
    ).scalar() or 0

    removed = 0
    touched: set[str] = set()
    if not dry_run and found:
        for sid, d, *_ in found:
            db.execute(
                text("DELETE FROM kline_technical WHERE stock_id=:s AND date=:d"),
                {"s": sid, "d": d},
            )
            removed += 1
            touched.add(sid)
        db.commit()
        if touched:
            _recompute_kline_indicators(db, sorted(touched))

    samples = [
        {"stock_id": sid, "date": str(d), "prev_close": pc, "close": c, "next_close": nc}
        for (sid, d, pc, c, nc) in found[:50]
    ]
    return {
        "stocks_scanned": int(total_stocks),
        "spikes_found": len(found),
        "spikes_removed": removed,
        "stocks_recomputed": len(touched),
        "dry_run": dry_run,
        "spike_ratio": spike_ratio,
        "samples": samples,
    }


def select_active_stock_ids(
    db: Session,
    min_volume: int = 2000,
    limit: int = 500,
    *,
    as_of: date | None = None,
) -> list[str]:
    """挑出指定有效交易日的完整正 OHLCV 股票；limit<=0 代表完整市場。"""
    latest = db.execute(
        text(
            """
            SELECT MAX(k.date)
            FROM kline_technical k
            JOIN stock_basic s ON s.stock_id=k.stock_id
            WHERE k.open IS NOT NULL AND k.high IS NOT NULL
              AND k.low IS NOT NULL AND k.close IS NOT NULL
              AND k.volume IS NOT NULL
              AND k.open>0 AND k.high>0 AND k.low>0 AND k.close>0 AND k.volume>0
              AND LENGTH(s.stock_id)=4
              AND s.stock_id GLOB '[0-9][0-9][0-9][0-9]'
            """
        )
    ).fetchone()
    if as_of is None and (not latest or not latest[0]):
        return []
    last_d = as_of or latest[0]
    last_d_s = last_d.isoformat() if isinstance(last_d, date) else str(last_d)[:10]
    limit_sql = " LIMIT :n" if int(limit or 0) > 0 else ""
    params = {"d": last_d_s, "v": min_volume}
    if limit_sql:
        params["n"] = int(limit)
    rows = db.execute(
        text(
            f"""
            SELECT k.stock_id, k.volume
            FROM kline_technical k
            JOIN stock_basic s ON s.stock_id=k.stock_id
            WHERE k.date = :d AND k.volume >= :v
              AND k.open IS NOT NULL AND k.high IS NOT NULL
              AND k.low IS NOT NULL AND k.close IS NOT NULL
              AND k.open>0 AND k.high>0 AND k.low>0 AND k.close>0 AND k.volume>0
              AND LENGTH(s.stock_id)=4
              AND s.stock_id GLOB '[0-9][0-9][0-9][0-9]'
            ORDER BY k.volume DESC{limit_sql}
            """
        ),
        params,
    ).fetchall()
    return [str(r[0]) for r in rows]
