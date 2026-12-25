from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime
from typing import Any
import re
import requests
from sqlalchemy import inspect, text
from sqlalchemy.orm import Session


UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)


def normalize_official_url(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw or raw.lower() in {"無", "none", "n/a", "na", "-", "--"}:
        return ""
    if re.match(r"^https?://", raw, flags=re.I):
        return raw
    if re.match(r"^(?:www\.)?[a-z0-9][a-z0-9.-]*\.[a-z]{2,}(?:[/:?#].*)?$", raw, flags=re.I):
        return f"https://{raw}"
    return ""


def ensure_stock_profile_table(db: Session) -> None:
    db.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS stock_profile (
                stock_id TEXT PRIMARY KEY,
                symbol TEXT,
                summary TEXT,
                source TEXT,
                official_url TEXT,
                updated_at TEXT
            )
            """
        )
    )
    columns = {str(column["name"]) for column in inspect(db.bind).get_columns("stock_profile")}
    if "official_url" not in columns:
        db.execute(text("ALTER TABLE stock_profile ADD COLUMN official_url TEXT"))
    db.commit()


def _symbol_of(stock_id: str, t: str | None) -> str:
    return f"{stock_id}.TWO" if str(t or "").lower() == "tpex" else f"{stock_id}.TW"


def _fetch_yahoo_summary(symbol: str, timeout_sec: int = 10) -> str:
    url = (
        f"https://query2.finance.yahoo.com/v10/finance/quoteSummary/{symbol}"
        "?modules=assetProfile"
    )
    r = requests.get(url, headers={"User-Agent": UA}, timeout=timeout_sec)
    if r.status_code != 200:
        return ""
    j = r.json()
    res = (((j or {}).get("quoteSummary") or {}).get("result") or [])
    if not res:
        return ""
    ap = (res[0] or {}).get("assetProfile") or {}
    s = ap.get("longBusinessSummary") or ""
    return str(s).strip()


def enrich_stock_profiles_from_yahoo(
    db: Session,
    only_missing: bool = True,
    max_workers: int = 12,
    limit: int | None = None,
) -> dict[str, Any]:
    ensure_stock_profile_table(db)
    if only_missing:
        rows = db.execute(
            text(
                """
                SELECT sb.stock_id, sb.type
                FROM stock_basic sb
                LEFT JOIN stock_profile sp ON sp.stock_id = sb.stock_id
                WHERE sp.stock_id IS NULL OR COALESCE(sp.summary,'') = ''
                ORDER BY sb.stock_id
                """
            )
        ).fetchall()
    else:
        rows = db.execute(
            text("SELECT stock_id, type FROM stock_basic ORDER BY stock_id")
        ).fetchall()
    if limit and limit > 0:
        rows = rows[:limit]
    now = datetime.now().isoformat(timespec="seconds")
    tasks: list[tuple[str, str]] = []
    for sid, t in rows:
        sid_s = str(sid or "").strip()
        if not sid_s:
            continue
        tasks.append((sid_s, _symbol_of(sid_s, t)))
    ok = 0
    empty = 0
    fail = 0
    with ThreadPoolExecutor(max_workers=max(1, min(max_workers, 24))) as ex:
        fut_map = {
            ex.submit(_fetch_yahoo_summary, symbol): (sid, symbol)
            for sid, symbol in tasks
        }
        for fut in as_completed(fut_map):
            sid, symbol = fut_map[fut]
            try:
                summary = fut.result() or ""
            except Exception:
                summary = ""
            db.execute(
                text(
                    """
                    INSERT INTO stock_profile(stock_id, symbol, summary, source, updated_at)
                    VALUES (:sid, :symbol, :summary, 'yahoo', :ts)
                    ON CONFLICT(stock_id) DO UPDATE SET
                      symbol=excluded.symbol,
                      summary=CASE WHEN COALESCE(excluded.summary, '')<>'' THEN excluded.summary ELSE stock_profile.summary END,
                      source=CASE WHEN COALESCE(excluded.summary, '')<>'' THEN excluded.source ELSE stock_profile.source END,
                      updated_at=excluded.updated_at
                    """
                ),
                {"sid": sid, "symbol": symbol, "summary": summary, "ts": now},
            )
            if summary:
                ok += 1
            else:
                empty += 1
    db.commit()
    fail = max(0, len(tasks) - ok - empty)
    return {"ok": True, "requested": len(tasks), "filled": ok, "empty": empty, "failed": fail, "updated_at": now}


def enrich_stock_profiles_from_twse_openapi(db: Session) -> dict[str, Any]:
    ensure_stock_profile_table(db)
    sources = [
        ("https://openapi.twse.com.tw/v1/opendata/t187ap03_L", "twse_openapi"),
        ("https://openapi.twse.com.tw/v1/opendata/t187ap03_P", "twse_openapi"),
        ("https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O", "tpex_openapi"),
    ]
    valid_rows = db.execute(text("SELECT stock_id FROM stock_basic")).fetchall()
    valid_ids = {str(r[0]) for r in valid_rows if r and r[0]}
    stock_basic_columns = {str(column["name"]) for column in inspect(db.get_bind()).get_columns("stock_basic")}
    now = datetime.now().isoformat(timespec="seconds")
    touched = 0
    source_counts = {"twse_openapi": 0, "tpex_openapi": 0}
    for u, source_label in sources:
        try:
            resp = requests.get(u, timeout=20, headers={"User-Agent": UA})
            if resp.status_code != 200:
                continue
            arr = resp.json()
            if not isinstance(arr, list):
                continue
        except Exception:
            continue
        for x in arr:
            if not isinstance(x, dict):
                continue
            sid = str(x.get("公司代號") or x.get("SecuritiesCompanyCode") or "").strip()
            if not sid or sid not in valid_ids:
                continue
            official_url = normalize_official_url(x.get("網址") or x.get("WebAddress"))
            summary = " ".join(
                [
                    str(x.get("公司名稱") or x.get("CompanyName") or ""),
                    str(x.get("公司簡稱") or x.get("CompanyAbbreviation") or ""),
                    str(x.get("英文簡稱") or x.get("Symbol") or ""),
                    official_url,
                ]
            ).strip()
            if not summary:
                continue
            db.execute(
                text(
                    """
                    INSERT INTO stock_profile(stock_id, symbol, summary, source, official_url, updated_at)
                    VALUES (:sid, :symbol, :summary, :source, :official_url, :ts)
                    ON CONFLICT(stock_id) DO UPDATE SET
                      symbol=excluded.symbol,
                      summary=CASE
                        WHEN stock_profile.source='yahoo' AND LENGTH(TRIM(COALESCE(stock_profile.summary, '')))>=60
                        THEN stock_profile.summary
                        ELSE excluded.summary
                      END,
                      source=CASE
                        WHEN stock_profile.source='yahoo' AND LENGTH(TRIM(COALESCE(stock_profile.summary, '')))>=60
                        THEN stock_profile.source
                        ELSE excluded.source
                      END,
                      official_url=CASE
                        WHEN COALESCE(excluded.official_url, '')<>'' THEN excluded.official_url
                        ELSE stock_profile.official_url
                      END,
                      updated_at=excluded.updated_at
                    """
                ),
                {
                    "sid": sid,
                    "symbol": sid,
                    "summary": summary,
                    "source": source_label,
                    "official_url": official_url,
                    "ts": now,
                },
            )
            listing_raw = str(
                x.get("上市日期")
                or x.get("上櫃日期")
                or x.get("DateOfListing")
                or ""
            ).strip()
            listing_date: date | None = None
            if listing_raw:
                normalized = listing_raw.replace("/", "-").replace(".", "-")
                try:
                    if len(normalized) == 8 and normalized.isdigit():
                        listing_date = datetime.strptime(normalized, "%Y%m%d").date()
                    elif len(normalized) == 7 and normalized.isdigit():
                        listing_date = date(
                            int(normalized[:3]) + 1911,
                            int(normalized[3:5]),
                            int(normalized[5:7]),
                        )
                    else:
                        listing_date = date.fromisoformat(normalized[:10])
                except ValueError:
                    listing_date = None
            if listing_date is not None and "list_date" in stock_basic_columns:
                db.execute(
                    text(
                        "UPDATE stock_basic SET list_date=COALESCE(list_date, :list_date) WHERE stock_id=:sid"
                    ),
                    {"list_date": listing_date.isoformat(), "sid": sid},
                )
            touched += 1
            source_counts[source_label] += 1
    db.commit()
    return {"ok": True, "touched": touched, "sources": source_counts, "updated_at": now}
