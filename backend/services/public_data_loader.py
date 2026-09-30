# backend/services/public_data_loader.py
from __future__ import annotations

import csv
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, timedelta
from io import StringIO
from typing import Iterable

import pandas as pd
import requests
import urllib3
from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.models import CustodianShareholders, InstitutionalDaily, KLineTechnical

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

_UA = {"User-Agent": "Mozilla/5.0 (ChipSoftware/1.0)", "Accept": "*/*"}


def _daterange(start: date, end: date) -> Iterable[date]:
    cur = start
    while cur <= end:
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


def _fetch_twse_daily_ohlcv(d: date) -> list[dict]:
    j = requests.get(
        "https://www.twse.com.tw/exchangeReport/MI_INDEX",
        params={"response": "json", "date": d.strftime("%Y%m%d"), "type": "ALLBUT0999"},
        headers=_UA,
        timeout=25,
        verify=False,
    ).json()
    if j.get("stat") != "OK":
        return []
    tables = j.get("tables") or []
    if len(tables) < 9:
        return []
    rows = tables[8].get("data") or []
    out = []
    for r in rows:
        sid = str(r[0]).strip()
        if not sid.isdigit() or len(sid) != 4:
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


def _parse_twse_institutional_rows(d: date, rows: list[list]) -> list[InstitutionalDaily]:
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
    payload = requests.get(
        "https://www.tpex.org.tw/www/zh-tw/insti/dailyTrade",
        params={"type": "Daily", "sect": "EW", "date": d.strftime("%Y/%m/%d")},
        headers=_UA,
        timeout=35,
        verify=False,
    ).json()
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


def _parse_tpex_close_quote_rows(rows: object) -> list[dict]:
    """Normalize one TPEx close-quote payload without trusting partial rows."""
    if not isinstance(rows, list):
        return []
    out: list[dict] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        trade_date = _parse_tpex_roc_date(str(row.get("Date", "")))
        stock_id = str(row.get("SecuritiesCompanyCode", "")).strip()
        if trade_date is None or not stock_id.isdigit() or len(stock_id) != 4:
            continue
        out.append(
            {
                "date": trade_date,
                "stock_id": stock_id,
                "open": _to_float(row.get("Open")),
                "high": _to_float(row.get("High")),
                "low": _to_float(row.get("Low")),
                "close": _to_float(row.get("Close")),
                # Both TPEx close-quote feeds report shares.
                "volume": _shares_to_lots(row.get("TradingShares")),
            }
        )
    return out


def _parse_twse_institutional_payload(payload: dict, d: date) -> list[InstitutionalDaily]:
    """Parse only an exact-date official TWSE T86 JSON response."""
    if payload.get("stat") != "OK" or str(payload.get("date") or "") != d.strftime("%Y%m%d"):
        return []
    rows = payload.get("data") or []
    if not isinstance(rows, list):
        return []
    return _parse_twse_institutional_rows(d, rows)


def _parse_twse_institutional_csv(raw: bytes, d: date) -> list[InstitutionalDaily]:
    """Parse TWSE's independently rendered CP950 T86 download, exact date only."""
    text_csv = raw.decode("cp950", errors="strict").lstrip("\ufeff")
    reader = csv.reader(StringIO(text_csv))
    rows = list(reader)
    if len(rows) < 3 or not rows[0]:
        return []
    match = re.search(r"(\d{3})年(\d{2})月(\d{2})日", str(rows[0][0]))
    if not match:
        return []
    declared = date(int(match.group(1)) + 1911, int(match.group(2)), int(match.group(3)))
    if declared != d:
        return []
    return _parse_twse_institutional_rows(d, rows[2:])


def _fetch_twse_institutional(d: date) -> list[InstitutionalDaily]:
    """Fetch exact-date T86 with an official JSON/CSV failover.

    The JSON view was unavailable from Cloud Run for the entire 2026-08-07
    mainforce window even though the independently rendered official CSV later
    remained accessible.  A missing TWSE half left only 779 TPEx stocks and
    permanently invalidated that session.  Both paths are the same TWSE T86
    report; each parser independently proves the report's declared date before
    any row can be committed.
    """
    endpoint = "https://www.twse.com.tw/rwd/zh/fund/T86"
    base_params = {"date": d.strftime("%Y%m%d"), "selectType": "ALLBUT0999"}
    failures: list[str] = []
    for response_type in ("json", "csv"):
        try:
            response = requests.get(
                endpoint,
                params={**base_params, "response": response_type},
                headers=_UA,
                timeout=30,
                verify=False,
            )
            response.raise_for_status()
            parsed = (
                _parse_twse_institutional_payload(response.json(), d)
                if response_type == "json"
                else _parse_twse_institutional_csv(response.content, d)
            )
            if parsed:
                return parsed
            failures.append(f"{response_type}: empty or wrong declared date")
        except Exception as exc:
            failures.append(f"{response_type}: {type(exc).__name__}")
    print(
        f"TWSE T86 exact-date fetch failed for {d.isoformat()}: " + "; ".join(failures),
        flush=True,
    )
    return []


def _parse_tpex_exact_date_payload(payload: object, expected_date: date) -> list[dict]:
    """Normalize TPEx's official date-addressable after-trading response."""
    if not isinstance(payload, dict) or payload.get("stat") != "ok":
        return []
    if str(payload.get("date") or "") != expected_date.strftime("%Y%m%d"):
        return []
    tables = payload.get("tables") or []
    if not isinstance(tables, list) or not tables or not isinstance(tables[0], dict):
        return []
    table = tables[0]
    declared_date = _parse_roc_slash_date(str(table.get("date") or ""))
    if declared_date != expected_date:
        return []
    rows = table.get("data") or []
    if not isinstance(rows, list):
        return []
    out: list[dict] = []
    for row in rows:
        if not isinstance(row, list) or len(row) < 8:
            continue
        stock_id = str(row[0]).strip()
        if not stock_id.isdigit() or len(stock_id) != 4:
            continue
        out.append(
            {
                "date": expected_date,
                "stock_id": stock_id,
                "open": _to_float(row[4]),
                "high": _to_float(row[5]),
                "low": _to_float(row[6]),
                "close": _to_float(row[2]),
                "volume": _shares_to_lots(row[7]),
            }
        )
    return out


def _fetch_tpex_current_ohlcv(start: date, end: date) -> list[dict]:
    """Fetch TPEx's exact end-date close snapshot before history rolls forward."""
    if end < start:
        return []
    # The date-addressable after-trading endpoint is the primary source.  The
    # latest-only OpenAPI snapshot can remain on the prior session well after
    # the 13:45 writer starts, while this official endpoint accepts an exact
    # target and declares the returned date in both the root and table.
    for attempt in range(3):
        try:
            response = requests.post(
                "https://www.tpex.org.tw/www/zh-tw/afterTrading/otc",
                data={"date": end.strftime("%Y%m%d"), "type": "EW", "response": "json"},
                headers=_UA,
                timeout=45,
                verify=False,
            )
            response.raise_for_status()
            parsed = _parse_tpex_exact_date_payload(response.json(), end)
            if parsed:
                return parsed
        except Exception:
            pass
        if attempt < 2:
            time.sleep(1.5 * (attempt + 1))

    # Retain the latest-only OpenAPI as a bounded fallback, but accept it only
    # when every row's own ROC date equals the requested target.
    for attempt in range(3):
        try:
            response = requests.get(
                "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_quotes",
                headers=_UA,
                timeout=45,
                verify=False,
            )
            response.raise_for_status()
            return [
                row
                for row in _parse_tpex_close_quote_rows(response.json())
                if row["date"] == end
            ]
        except Exception:
            if attempt < 2:
                time.sleep(1.5 * (attempt + 1))
    return []


def _fetch_tpex_daily_ohlcv_range(start: date, end: date) -> list[dict]:
    rows = []
    for attempt in range(3):
        try:
            rows = requests.get(
                "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes",
                headers=_UA,
                timeout=45,
                verify=False,
            ).json()
            break
        except Exception:
            if attempt == 2:
                return []
            time.sleep(1.5 * (attempt + 1))
    parsed = _parse_tpex_close_quote_rows(rows)
    out = [row for row in parsed if start <= row["date"] <= end]
    # 若指定區間剛好沒有資料，回退到「最新可得交易日」（限 end 前 7 日內）
    if not out and parsed:
        latest = (
            max(row["date"] for row in parsed if row["date"] <= end)
            if any(row["date"] <= end for row in parsed)
            else None
        )
        if latest is not None and (end - latest).days <= 7:
            out.extend(row for row in parsed if row["date"] == latest)
    return out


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
    written_dates: set[date] = set()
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
        written_dates.add(x["date"])
    db.commit()
    if updated > 0:
        _invalidate_refreshed_screens(db, start, end, written_dates)
        _recompute_kline_indicators(db, [sid])

    return {
        "stock_id": sid,
        "source": source,
        "updated": updated,
        "start": str(start),
        "end": str(end),
    }


def _recompute_kline_indicators(db: Session, stock_ids: list[str]) -> int:
    from backend.services.bulk_write import upsert_many

    updated = 0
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
                SELECT date, open, high, low, close, volume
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
        df = pd.DataFrame(rows, columns=["date", "open", "high", "low", "close", "volume"])
        c = pd.to_numeric(df["close"], errors="coerce")
        h = pd.to_numeric(df["high"], errors="coerce")
        l = pd.to_numeric(df["low"], errors="coerce")
        low_9 = l.rolling(9).min()
        high_9 = h.rolling(9).max()
        rsv = (c - low_9) / (high_9 - low_9 + 1e-10) * 100
        df["kd_k"] = rsv.ewm(com=2, adjust=False).mean()
        df["kd_d"] = df["kd_k"].ewm(com=2, adjust=False).mean()
        df["boll_mid"] = c.rolling(20).mean()
        std20 = c.rolling(20).std()
        df["boll_upper"] = df["boll_mid"] + 2 * std20
        df["boll_lower"] = df["boll_mid"] - 2 * std20
        df["ma20"] = c.rolling(20).mean()
        df["ma20_slope_pct"] = (df["ma20"] - df["ma20"].shift(1)) / (df["ma20"].shift(1) + 1e-10) * 100
        for _, row in df.iterrows():
            batch.append(
                {
                    "sid": sid,
                    "d": row["date"],
                    "kd_k": None if pd.isna(row["kd_k"]) else float(row["kd_k"]),
                    "kd_d": None if pd.isna(row["kd_d"]) else float(row["kd_d"]),
                    "boll_upper": None if pd.isna(row["boll_upper"]) else float(row["boll_upper"]),
                    "boll_mid": None if pd.isna(row["boll_mid"]) else float(row["boll_mid"]),
                    "boll_lower": None if pd.isna(row["boll_lower"]) else float(row["boll_lower"]),
                    "ma20": None if pd.isna(row["ma20"]) else float(row["ma20"]),
                    "ma20_slope_pct": None if pd.isna(row["ma20_slope_pct"]) else float(row["ma20_slope_pct"]),
                }
            )
        if len(batch) >= 8000:
            updated += upsert_many(db, update_sql, batch, commit=True)
            batch.clear()
    if batch:
        updated += upsert_many(db, update_sql, batch, commit=True)
    return updated


def _fetch_twse_day_bundle(d: date) -> tuple[date, list[dict], list[dict]]:
    """單日抓取 TWSE K 線與上市/上櫃法人，回傳純 dict。"""
    try:
        ohlcv = _fetch_twse_daily_ohlcv(d)
    except Exception:
        ohlcv = []
    # 法人部分另外包一份 dict（避免把 ORM 物件帶出執行緒）
    inst_rows: list[dict] = []
    try:
        for r in _fetch_twse_institutional(d):
            inst_rows.append(
                {"date": r.date, "stock_id": r.stock_id, "name": r.name, "buy": r.buy, "sell": r.sell}
            )
    except Exception:
        pass
    try:
        for r in _fetch_tpex_institutional(d):
            inst_rows.append(
                {"date": r.date, "stock_id": r.stock_id, "name": r.name, "buy": r.buy, "sell": r.sell}
            )
    except Exception:
        pass
    return d, ohlcv, inst_rows


def _invalidate_refreshed_screens(
    db: Session, start: date, end: date, written_dates: Iterable[date]
) -> None:
    """Invalidate the inclusive overlap and any actual TPEx fallback dates."""
    from backend.services.screen_cache import invalidate_as_of, invalidate_range

    invalidate_range(db, start, end)
    # The history feed may return its latest prior session outside an exact
    # requested range.  Preserve unrelated historical snapshots, but never
    # leave a cached screen for an actually rewritten fallback date.
    for written_date in sorted(set(written_dates)):
        if written_date < start or written_date > end:
            invalidate_as_of(db, as_of=written_date)


def load_twse_public_data(db: Session, start: date, end: date, max_workers: int = 6) -> dict:
    kline_upsert = 0
    inst_upsert = 0
    touched: set[str] = set()
    written_dates: set[date] = set()
    days = list(_daterange(start, end))

    # 並行抓取每日資料，再在主執行緒序列化寫入 DB
    with ThreadPoolExecutor(max_workers=max(1, min(max_workers, 8))) as pool:
        futures = [pool.submit(_fetch_twse_day_bundle, d) for d in days]
        bundles: list[tuple[date, list[dict], list[dict]]] = []
        for fut in as_completed(futures):
            try:
                bundles.append(fut.result())
            except Exception:
                continue

    bundles.sort(key=lambda t: t[0])
    for d, ohlcv, inst in bundles:
        for x in ohlcv:
            touched.add(x["stock_id"])
            written_dates.add(x["date"])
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
            kline_upsert += 1
        for row in inst:
            touched.add(row["stock_id"])
            written_dates.add(row["date"])
            db.merge(InstitutionalDaily(**row))
            inst_upsert += 1
        db.commit()

    # TPEx's rolling historical feed can lag the just-closed session.  Merge the
    # dedicated current close snapshot after it so the 13:45 writer can publish
    # both listed and OTC candles before the 14:30 deadline.  The snapshot is
    # accepted only when its own declared date falls inside this exact range.
    tpex_ohlcv = _fetch_tpex_daily_ohlcv_range(start, end)
    tpex_current_ohlcv = _fetch_tpex_current_ohlcv(start, end)
    tpex_by_key = {
        (row["date"], row["stock_id"]): row
        for row in [*tpex_ohlcv, *tpex_current_ohlcv]
    }
    tpex_upsert = 0
    for x in tpex_by_key.values():
        touched.add(x["stock_id"])
        written_dates.add(x["date"])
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
        tpex_upsert += 1
    db.commit()
    if inst_upsert > 0 or kline_upsert > 0 or tpex_upsert > 0:
        # Invalidate before indicator recomputation can fail.  Cache failures
        # propagate so a stale derived result cannot be published as success.
        _invalidate_refreshed_screens(db, start, end, written_dates)
    ind_updated = _recompute_kline_indicators(db, sorted(touched))
    return {
        "kline_upserted": kline_upsert,
        "kline_tpex_upserted": tpex_upsert,
        "kline_tpex_history_rows": len(tpex_ohlcv),
        "kline_tpex_current_rows": len(tpex_current_ohlcv),
        "kline_tpex_current_dates": sorted(
            {row["date"].isoformat() for row in tpex_current_ohlcv}
        ),
        "institutional_upserted": inst_upsert,
        "indicator_rows_updated": ind_updated,
        "stocks_touched": len(touched),
        "start": str(start),
        "end": str(end),
    }


# --- TDCC 集保戶股權分散開放資料（每週五更新一次） ---
def _fetch_tdcc_custodian_csv() -> list[dict]:
    r = requests.get(
        "https://smart.tdcc.com.tw/opendata/getOD.ashx",
        params={"id": "1-5"},
        headers=_UA,
        timeout=45,
        verify=False,
        allow_redirects=True,
    )
    r.encoding = "utf-8"
    text_csv = r.text.lstrip("\ufeff")
    df = pd.read_csv(StringIO(text_csv))
    # 欄位：資料日期, 證券代號, 持股分級, 人數, 股數, 占集保庫存數比例%
    df.columns = [c.strip() for c in df.columns]
    rename = {
        "資料日期": "date_raw",
        "證券代號": "stock_id",
        "持股分級": "level",
        "人數": "people",
        "股數": "shares",
        "占集保庫存數比例%": "percent",
    }
    df = df.rename(columns=rename)
    records: list[dict] = []
    for _, row in df.iterrows():
        try:
            d_raw = str(row["date_raw"]).strip()
            if len(d_raw) != 8 or not d_raw.isdigit():
                continue
            d = date(int(d_raw[:4]), int(d_raw[4:6]), int(d_raw[6:8]))
            sid = str(row["stock_id"]).strip()
            if not sid.isdigit() or len(sid) < 4:
                continue
            records.append(
                {
                    "date": d,
                    "stock_id": sid,
                    "level": str(row["level"]).strip(),
                    "people": _to_int(row["people"]),
                    "shares": _to_int(row["shares"]),
                    "percent": _to_float(row["percent"]) or 0.0,
                }
            )
        except Exception:
            continue
    return records


def load_custodian_tdcc(db: Session) -> dict:
    """抓取集保中心最新一週股權分散表，匯入 custodian_shareholders。"""
    records = _fetch_tdcc_custodian_csv()
    if not records:
        return {"upserted": 0, "stocks": 0, "dates": []}
    inserted = 0
    dates_seen: set[date] = set()
    stocks: set[str] = set()
    for rec in records:
        dates_seen.add(rec["date"])
        stocks.add(rec["stock_id"])
        db.merge(
            CustodianShareholders(
                date=rec["date"],
                stock_id=rec["stock_id"],
                holding_shares_level=rec["level"],
                people=rec["people"],
                unit=rec["shares"],
                percent=rec["percent"],
            )
        )
        inserted += 1
    db.commit()
    return {
        "upserted": inserted,
        "stocks": len(stocks),
        "dates": sorted(str(d) for d in dates_seen),
    }


def delete_kline_before(db: Session, cutoff: date) -> int:
    """刪除指定日期之前的 K 線與法人資料，避免不連續 gap。"""
    res1 = db.execute(text("DELETE FROM kline_technical WHERE date < :d"), {"d": cutoff})
    res2 = db.execute(text("DELETE FROM institutional_daily WHERE date < :d"), {"d": cutoff})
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
    limit_sql = " LIMIT :n" if int(limit or 0) > 0 else ""
    params = {"d": last_d, "v": min_volume}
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
