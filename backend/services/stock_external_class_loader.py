from __future__ import annotations

from datetime import datetime
import csv
import io
from typing import Any
import requests
from sqlalchemy import text
from sqlalchemy.orm import Session


UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

RAW_URLS = [
    "https://raw.githubusercontent.com/mlouielu/twstock/master/twstock/codes/twse_equities.csv",
    "https://raw.githubusercontent.com/mlouielu/twstock/master/twstock/codes/tpex_equities.csv",
]


def ensure_stock_external_class_table(db: Session) -> None:
    db.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS stock_external_class (
                stock_id TEXT PRIMARY KEY,
                source TEXT,
                ext_group TEXT,
                ext_market TEXT,
                ext_type TEXT,
                ext_cfi TEXT,
                updated_at TEXT
            )
            """
        )
    )
    db.commit()


def enrich_from_twstock_codes(db: Session) -> dict[str, Any]:
    ensure_stock_external_class_table(db)
    now = datetime.now().isoformat(timespec="seconds")
    touched = 0
    for u in RAW_URLS:
        try:
            r = requests.get(u, timeout=20, headers={"User-Agent": UA})
            if r.status_code != 200:
                continue
            text_data = r.text or ""
        except Exception:
            continue
        try:
            reader = csv.DictReader(io.StringIO(text_data))
        except Exception:
            continue
        for row in reader:
            sid = str(row.get("code") or "").strip()
            if not sid:
                continue
            ext_group = str(row.get("group") or "").strip()
            ext_market = str(row.get("market") or "").strip()
            ext_type = str(row.get("type") or "").strip()
            ext_cfi = str(row.get("CFI") or "").strip()
            db.execute(
                text(
                    """
                    INSERT INTO stock_external_class(stock_id, source, ext_group, ext_market, ext_type, ext_cfi, updated_at)
                    VALUES (:sid, 'twstock', :grp, :mkt, :typ, :cfi, :ts)
                    ON CONFLICT(stock_id) DO UPDATE SET
                      source=excluded.source,
                      ext_group=excluded.ext_group,
                      ext_market=excluded.ext_market,
                      ext_type=excluded.ext_type,
                      ext_cfi=excluded.ext_cfi,
                      updated_at=excluded.updated_at
                    """
                ),
                {"sid": sid, "grp": ext_group, "mkt": ext_market, "typ": ext_type, "cfi": ext_cfi, "ts": now},
            )
            touched += 1
    db.commit()
    return {"ok": True, "source": "twstock", "touched": touched, "updated_at": now}
