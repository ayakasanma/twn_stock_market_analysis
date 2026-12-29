#!/usr/bin/env python3
"""Build a real historical Taiwan stock market SQLite research dataset.

Populates a scratch SQLite database (NEVER repo root chip_strategy.db unless
--allow-repo-db is explicitly passed) from verified live public market sources:
  1. Cloudflare Pages production static API (2,001 TW stocks, valuation snapshots,
     theme tags, 8Q EPS, 58 tracked ETFs x 2 dates, per-stock 60m PE / top-20
     broker branches / custodian total accounts / capital snapshot).
  2. MOPSOV public monthly revenue CSVs (24 months, NT$ thousands).
  3. Yahoo Finance 10y daily OHLCV + adjclose + dividends + splits (converted to
     Asia/Taipei trading dates and board lots, with trailing technical indicators
     matching backend/services/public_data_loader.py and 1-to-1 lockstep
     kline_adjusted_research rows).
  4. TWSE T86 + TPEx dailyTrade historical institutional flows (stored in SHARES).

Usage:
  SCHEDULER_ENABLED=false ./venv/bin/python scripts/fetch_research_dataset.py \
    --output-db /tmp/twn_stock_research/market_history.db \
    [--max-stocks N] [--years 10] [--inst-days 120] [--resume] [--allow-repo-db]
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import csv
from datetime import date, datetime, timedelta, timezone
import io
import json
import math
import os
from pathlib import Path
import random
import re
import sqlite3
import sys
import threading
import time
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

REPO_ROOT = Path(__file__).resolve().parents[1]
REPO_DB_PATH = (REPO_ROOT / "chip_strategy.db").resolve(strict=False)
TAIPEI_TZ = ZoneInfo("Asia/Taipei")

PAGES_STATIC_BASE = "https://twn-stock-market-analysis.pages.dev/static-api"
YAHOO_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{sym}"
TWSE_T86_URL = "https://www.twse.com.tw/fund/T86"
TPEX_INST_URL = "https://www.tpex.org.tw/www/zh-tw/insti/dailyTrade"
MOPSOV_REV_URL = "https://mopsov.twse.com.tw/nas/t21/{mkt}/t21sc03_{roc_y}_{m}.csv"
TWSE_OPENAPI_ETF_URL = "https://openapi.twse.com.tw/v1/opendata/t187ap47_L"

PRIORITY_BENCHMARK_STOCKS: tuple[str, ...] = ("2330", "8358", "2603")
FOUR_DIGIT_RE = re.compile(r"^\d{4}$")
ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (ChipSoftware/1.0)",
    "Accept": "*/*",
}

_THREAD_LOCAL = threading.local()


# ---------------------------------------------------------------------------
# Safety guards, bounds validation & pure helpers (offline-testable)
# ---------------------------------------------------------------------------


def _guard_output_db_path(raw_output_db: str, *, allow_repo_db: bool) -> Path:
    """Refuse to overwrite repository root chip_strategy.db (or its SQLite sidecars) unless explicitly allowed.

    Must be executed BEFORE creating directories, importing backend.database, or
    opening any SQLite connection so repo chip_strategy.db cannot be mutated.
    """
    if not isinstance(raw_output_db, str) or not raw_output_db.strip():
        raise ValueError("--output-db must be a non-empty file path")
    raw_path = Path(raw_output_db.strip()).expanduser()
    resolved_target = raw_path.resolve(strict=False)
    real_target = Path(os.path.realpath(str(raw_path)))
    parent_real_target = Path(os.path.realpath(str(raw_path.parent))) / raw_path.name

    if resolved_target.is_dir() or real_target.is_dir():
        raise ValueError(
            f"--output-db must be a file path, not an existing directory: '{raw_output_db}'"
        )

    protected_paths = (
        REPO_DB_PATH,
        REPO_DB_PATH.with_name(f"{REPO_DB_PATH.name}-wal"),
        REPO_DB_PATH.with_name(f"{REPO_DB_PATH.name}-shm"),
        REPO_DB_PATH.with_name(f"{REPO_DB_PATH.name}-journal"),
    )
    protected_resolved: set[Path] = set()
    for prot in protected_paths:
        protected_resolved.add(prot)
        protected_resolved.add(prot.resolve(strict=False))
        protected_resolved.add(Path(os.path.realpath(str(prot))))

    same_inode = False
    for cand in (resolved_target, real_target, parent_real_target):
        if not cand.exists():
            continue
        for prot in protected_paths:
            if not prot.exists():
                continue
            try:
                if os.path.samefile(cand, prot):
                    same_inode = True
                    break
            except OSError:
                pass
        if same_inode:
            break

    is_repo_db = (
        resolved_target in protected_resolved
        or real_target in protected_resolved
        or parent_real_target in protected_resolved
        or same_inode
    )
    if is_repo_db and not allow_repo_db:
        raise PermissionError(
            f"Refusing to overwrite repository database or sidecar {REPO_DB_PATH} "
            f"(resolved from '{raw_output_db}'). Pass --allow-repo-db explicitly "
            "to override, or use a scratch path such as "
            "/tmp/twn_stock_research/market_history.db."
        )
    return resolved_target


def _validate_cli_bounds(*, max_stocks: int | None, years: int, inst_days: int) -> None:
    if max_stocks is not None and (_is_bool_like(max_stocks) or max_stocks < 1):
        raise ValueError(f"--max-stocks must be >= 1, got {max_stocks!r}")
    if _is_bool_like(years) or years < 1:
        raise ValueError(f"--years must be >= 1, got {years!r}")
    if _is_bool_like(inst_days) or inst_days < 0:
        raise ValueError(f"--inst-days must be >= 0, got {inst_days!r}")


def unix_ts_to_taipei_iso(ts: int | float) -> str:
    """Convert Unix seconds to Taiwan (Asia/Taipei, UTC+8) ISO date string."""
    return datetime.fromtimestamp(float(ts), tz=TAIPEI_TZ).date().isoformat()


def yahoo_symbols_for_stock(stock_id: str, market_hint: str | None = None) -> list[str]:
    """Return ordered Yahoo Finance ticker candidates (.TWO first for TPEx)."""
    m = (market_hint or "").strip().lower()
    if m == "tpex":
        return [f"{stock_id}.TWO", f"{stock_id}.TW"]
    return [f"{stock_id}.TW", f"{stock_id}.TWO"]


def _is_bool_like(val: Any) -> bool:
    if isinstance(val, bool):
        return True
    t = type(val)
    return t.__module__ == "numpy" and t.__name__ in ("bool", "bool_")


def _to_finite_float(val: Any) -> float | None:
    if val is None or _is_bool_like(val):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(num):
        return None
    return num


def _parse_int_comma(val: Any) -> int:
    if val is None or _is_bool_like(val):
        return 0
    if isinstance(val, (int, float)):
        try:
            f = float(val)
        except OverflowError:
            return 0
        return int(val) if math.isfinite(f) else 0
    s = str(val).replace(",", "").replace(" ", "").strip()
    if not s or s in {"-", "--", "---", "N/A", "nan", "NaN"}:
        return 0
    try:
        num = float(s)
        return int(round(num)) if math.isfinite(num) else 0
    except (ValueError, OverflowError):
        return 0


def _parse_float_comma(val: Any) -> float | None:
    if val is None or _is_bool_like(val):
        return None
    if isinstance(val, (int, float)):
        try:
            f = float(val)
        except OverflowError:
            return None
        return f if math.isfinite(f) else None
    s = str(val).replace(",", "").replace("%", "").replace(" ", "").strip()
    if not s or s in {"-", "--", "---", "N/A", "nan", "NaN"}:
        return None
    try:
        f = float(s)
        return f if math.isfinite(f) else None
    except (ValueError, OverflowError):
        return None


def sanitize_adjusted_row(
    stock_id: Any,
    date_iso: Any,
    adj_close: Any,
    dividend: Any = None,
    split_ratio: Any = None,
) -> dict[str, Any] | None:
    """Validate and sanitize one kline_adjusted_research row.

    - Rejects missing/invalid stock_id, non-ISO date_iso, or null/bool/non-finite/<=0 adj_close.
    - Sanitizes invalid/negative dividend -> 0.0.
    - Sanitizes invalid/<=0 split_ratio -> 1.0.
    """
    if stock_id is None or _is_bool_like(stock_id):
        return None
    sid = str(stock_id).strip()
    if not sid:
        return None
    if not isinstance(date_iso, str):
        return None
    d_str = date_iso.strip()
    if not ISO_DATE_RE.match(d_str):
        return None
    try:
        date.fromisoformat(d_str)
    except ValueError:
        return None

    adj_val = _to_finite_float(adj_close)
    if adj_val is None or adj_val <= 0.0:
        return None

    div_val = _to_finite_float(dividend)
    if div_val is None or div_val < 0.0:
        div_val = 0.0

    sp_val = _to_finite_float(split_ratio)
    if sp_val is None or sp_val <= 0.0:
        sp_val = 1.0

    return {
        "stock_id": sid,
        "date": d_str,
        "adj_close": adj_val,
        "dividend": div_val,
        "split_ratio": sp_val,
    }


def sanitize_yahoo_spikes_paired(
    kline_rows: list[dict[str, Any]],
    adj_rows: list[dict[str, Any]],
    spike_ratio: float = 1.40,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Filter isolated 1-day Yahoo spikes identically from kline and adjusted rows.

    Matches backend/services/public_data_loader.py:_sanitize_yahoo_spikes exactly so
    permanent corporate actions (such as 2603's 2022-09-07 cash capital reduction) are
    preserved while 1-day unadjusted/adjusted splice spikes are dropped in lockstep.
    """
    if len(kline_rows) < 3:
        return list(kline_rows), list(adj_rows)
    adj_by_date = {r["date"]: r for r in adj_rows}
    rows_sorted = sorted(kline_rows, key=lambda r: r["date"])
    keep_k: list[dict[str, Any]] = []
    keep_a: list[dict[str, Any]] = []
    n = len(rows_sorted)
    for i, r in enumerate(rows_sorted):
        if i == 0 or i == n - 1:
            keep_k.append(r)
            if r["date"] in adj_by_date:
                keep_a.append(adj_by_date[r["date"]])
            continue
        prev_close = keep_k[-1]["close"] if keep_k else rows_sorted[i - 1]["close"]
        next_close = rows_sorted[i + 1]["close"]
        if not prev_close or prev_close <= 0 or not next_close or next_close <= 0:
            keep_k.append(r)
            if r["date"] in adj_by_date:
                keep_a.append(adj_by_date[r["date"]])
            continue
        o, h, l, c = r["open"], r["high"], r["low"], r["close"]
        spike_up = (
            l >= prev_close * spike_ratio
            and o >= prev_close * spike_ratio
            and c >= prev_close * spike_ratio
            and next_close <= prev_close * 1.15
        )
        spike_down = (
            h <= prev_close / spike_ratio
            and o <= prev_close / spike_ratio
            and c <= prev_close / spike_ratio
            and next_close >= prev_close * 0.85
        )
        if spike_up or spike_down:
            continue
        keep_k.append(r)
        if r["date"] in adj_by_date:
            keep_a.append(adj_by_date[r["date"]])
    return keep_k, keep_a


def compute_kline_indicators(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Compute trailing KD(9,3,3), Bollinger(20,2sd ddof=1), MA20 and MA20 slope %.

    Exact numerical parity with backend/services/public_data_loader.py:441-460.
    """
    if not rows:
        return []
    ordered = sorted(rows, key=lambda r: str(r["date"]))
    out: list[dict[str, Any]] = []
    for r in ordered:
        item = dict(r)
        for col in ("kd_k", "kd_d", "boll_upper", "boll_mid", "boll_lower", "ma20", "ma20_slope_pct"):
            item.setdefault(col, None)
        out.append(item)

    valid_idx: list[int] = []
    for i, r in enumerate(out):
        o = _to_finite_float(r.get("open"))
        h = _to_finite_float(r.get("high"))
        l = _to_finite_float(r.get("low"))
        c = _to_finite_float(r.get("close"))
        v = _to_finite_float(r.get("volume"))
        if o and h and l and c and v and o > 0 and h > 0 and l > 0 and c > 0 and v > 0:
            valid_idx.append(i)

    if len(valid_idx) < 10:
        return out

    c_s = pd.Series([float(out[i]["close"]) for i in valid_idx], dtype="float64")
    h_s = pd.Series([float(out[i]["high"]) for i in valid_idx], dtype="float64")
    l_s = pd.Series([float(out[i]["low"]) for i in valid_idx], dtype="float64")

    low_9 = l_s.rolling(9).min()
    high_9 = h_s.rolling(9).max()
    rsv = (c_s - low_9) / (high_9 - low_9 + 1e-10) * 100.0
    kd_k = rsv.ewm(com=2, adjust=False).mean().to_numpy(dtype=np.float64)
    kd_d = pd.Series(kd_k, dtype="float64").ewm(com=2, adjust=False).mean().to_numpy(dtype=np.float64)

    ma20_s = c_s.rolling(20).mean()
    std20_s = c_s.rolling(20).std()  # ddof=1 matching public_data_loader.py:454
    boll_mid = ma20_s.to_numpy(dtype=np.float64)
    boll_upper = (ma20_s + 2.0 * std20_s).to_numpy(dtype=np.float64)
    boll_lower = (ma20_s - 2.0 * std20_s).to_numpy(dtype=np.float64)
    ma20_prev = ma20_s.shift(1)
    ma20_slope = ((ma20_s - ma20_prev) / (ma20_prev + 1e-10) * 100.0).to_numpy(dtype=np.float64)

    def _f(v: float) -> float | None:
        return float(v) if math.isfinite(float(v)) else None

    for pos, row_idx in enumerate(valid_idx):
        rec = out[row_idx]
        rec["kd_k"] = _f(kd_k[pos])
        rec["kd_d"] = _f(kd_d[pos])
        rec["boll_upper"] = _f(boll_upper[pos])
        rec["boll_mid"] = _f(boll_mid[pos])
        rec["boll_lower"] = _f(boll_lower[pos])
        rec["ma20"] = _f(boll_mid[pos])
        rec["ma20_slope_pct"] = _f(ma20_slope[pos])

    return out


# ---------------------------------------------------------------------------
# HTTP session & retry helpers
# ---------------------------------------------------------------------------


def _get_session() -> requests.Session:
    sess = getattr(_THREAD_LOCAL, "session", None)
    if sess is None:
        sess = requests.Session()
        sess.headers.update(HTTP_HEADERS)
        _THREAD_LOCAL.session = sess
    return sess


def _http_get_json(
    url: str,
    *,
    params: dict[str, Any] | None = None,
    timeout: float = 20.0,
    verify: bool = True,
    max_retries: int = 4,
    allow_404: bool = False,
) -> dict[str, Any] | list[Any] | None:
    sess = _get_session()
    req_url = url
    for attempt in range(max_retries):
        try:
            resp = sess.get(req_url, params=params, timeout=timeout, verify=verify)
            if resp.status_code == 200:
                return resp.json()
            if resp.status_code == 404 and allow_404:
                return None
            if resp.status_code in (429, 500, 502, 503, 504):
                if resp.status_code == 429 and "query1.finance.yahoo.com" in req_url:
                    req_url = req_url.replace("query1.finance.yahoo.com", "query2.finance.yahoo.com", 1)
                elif resp.status_code == 429 and "query2.finance.yahoo.com" in req_url:
                    req_url = req_url.replace("query2.finance.yahoo.com", "query1.finance.yahoo.com", 1)
                sleep_s = (2.0 ** attempt) * (1.5 if resp.status_code == 429 else 0.8) + random.uniform(0.1, 0.5)
                time.sleep(sleep_s)
                continue
            return None
        except (requests.RequestException, ValueError):
            if attempt + 1 < max_retries:
                time.sleep((2.0 ** attempt) * 0.7 + random.uniform(0.1, 0.4))
    return None


def _http_get_bytes(
    url: str,
    *,
    timeout: float = 20.0,
    verify: bool = True,
    max_retries: int = 3,
) -> bytes | None:
    sess = _get_session()
    for attempt in range(max_retries):
        try:
            resp = sess.get(url, timeout=timeout, verify=verify)
            if resp.status_code == 200:
                return resp.content
            if resp.status_code == 404:
                return None
            if resp.status_code in (429, 500, 502, 503, 504):
                time.sleep((2.0 ** attempt) * 0.8 + random.uniform(0.1, 0.4))
                continue
            return None
        except requests.RequestException:
            if attempt + 1 < max_retries:
                time.sleep((2.0 ** attempt) * 0.7 + random.uniform(0.1, 0.4))
    return None


# ---------------------------------------------------------------------------
# Database initialization & bulk upsert helpers
# ---------------------------------------------------------------------------


def _init_target_database(out_path: Path) -> sqlite3.Connection:
    """Create all 39 backend tables + kline_adjusted_research on a dedicated engine."""
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))

    from sqlalchemy import create_engine
    from sqlalchemy.pool import NullPool

    from backend.database import Base
    from backend import models  # noqa: F401
    from backend.services.db_migrations import run_migrations

    out_path.parent.mkdir(parents=True, exist_ok=True)
    target_engine = create_engine(
        f"sqlite:///{out_path}",
        connect_args={"check_same_thread": False},
        poolclass=NullPool,
    )
    try:
        Base.metadata.create_all(bind=target_engine)
        run_migrations(target_engine)
    finally:
        target_engine.dispose()

    conn = sqlite3.connect(str(out_path), timeout=30.0)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS kline_adjusted_research (
            stock_id TEXT NOT NULL,
            date TEXT NOT NULL,
            adj_close REAL NOT NULL,
            dividend REAL,
            split_ratio REAL,
            PRIMARY KEY (stock_id, date)
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_kline_adj_stock_date ON kline_adjusted_research(stock_id, date)"
    )
    conn.commit()
    return conn


def _table_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    rows = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
    return [str(r[1]) for r in rows]


def _upsert_batches(
    conn: sqlite3.Connection,
    sql: str,
    rows: list[tuple[Any, ...]],
    batch_size: int = 5000,
    *,
    commit: bool = True,
) -> int:
    if not rows:
        return 0
    total = 0
    for i in range(0, len(rows), batch_size):
        chunk = rows[i : i + batch_size]
        conn.executemany(sql, chunk)
        total += len(chunk)
    if commit:
        conn.commit()
    return total


# ---------------------------------------------------------------------------
# Phase 1: Bulk Pages + TWSE OpenAPI + MOPSOV monthly revenue
# ---------------------------------------------------------------------------


def _phase1_bulk_metadata(
    conn: sqlite3.Connection,
    *,
    max_stocks: int | None,
    resume: bool,
) -> tuple[list[dict[str, Any]], list[str], str, dict[str, Any]]:
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    stats: dict[str, Any] = {}

    # 1a. Universe from Pages coverage
    cov_payload = _http_get_json(f"{PAGES_STATIC_BASE}/api_data_coverage_stocks_limit_5000_offset_0.json")
    if not isinstance(cov_payload, dict) or not cov_payload.get("items"):
        raise RuntimeError("Failed to fetch stock universe from Cloudflare Pages static API")

    latest_kline_date = str(cov_payload.get("latest_kline_date") or date.today().isoformat())[:10]
    raw_items = [
        it for it in cov_payload.get("items", [])
        if isinstance(it, dict) and FOUR_DIGIT_RE.match(str(it.get("stock_id") or "").strip())
    ]

    # Prioritize benchmark stocks (2330, 8358, 2603), then kline_status=='ready', then stock_id
    prio_rank = {sid: idx for idx, sid in enumerate(PRIORITY_BENCHMARK_STOCKS)}

    def _sort_key(item: dict[str, Any]) -> tuple[int, int, str]:
        sid = str(item["stock_id"]).strip()
        p_rank = prio_rank.get(sid, 99)
        ready_rank = 0 if item.get("kline_status") == "ready" else 1
        return (p_rank, ready_rank, sid)

    raw_items.sort(key=_sort_key)
    if max_stocks is not None:
        selected_items = raw_items[:max_stocks]
    else:
        selected_items = raw_items

    selected_sids = {str(it["stock_id"]).strip() for it in selected_items}
    stats["selected_stocks"] = len(selected_items)
    stats["pages_latest_kline_date"] = latest_kline_date

    # 1b. Valuation snapshot + theme cache (single bulk JSON)
    val_payload = _http_get_json(f"{PAGES_STATIC_BASE}/api_valuation_sort_stock_id_direction_asc_limit_5000.json")
    chinese_industry_by_sid: dict[str, str] = {}
    val_items = val_payload.get("items", []) if isinstance(val_payload, dict) else []
    val_cols = _table_columns(conn, "valuation_snapshot")
    val_rows: list[tuple[Any, ...]] = []
    theme_rows: list[tuple[Any, ...]] = []

    for it in val_items:
        if not isinstance(it, dict):
            continue
        sid = str(it.get("stock_id") or "").strip()
        if sid not in selected_sids:
            continue
        ind_zh = str(it.get("industry") or "").strip()
        if ind_zh:
            chinese_industry_by_sid[sid] = ind_zh
        pg = str(it.get("precise_group") or "").strip() or None
        tags = it.get("hot_tags")
        if isinstance(tags, list):
            tags_json = json.dumps([str(x) for x in tags if x is not None], ensure_ascii=False)
        elif isinstance(tags, str):
            tags_json = tags
        else:
            tags_json = "[]"
        theme_rows.append(
            (
                sid,
                str(it.get("name") or "").strip(),
                ind_zh or None,
                pg,
                tags_json,
                str(it.get("theme_updated_at") or it.get("updated_at") or now_iso),
            )
        )
        row_vals: list[Any] = []
        for col in val_cols:
            v = it.get(col)
            if isinstance(v, (dict, list)):
                v = json.dumps(v, ensure_ascii=False)
            row_vals.append(v)
        val_rows.append(tuple(row_vals))

    # Upsert stock_basic (4-digit equities only; type='twse'|'tpex')
    stock_basic_rows: list[tuple[Any, ...]] = []
    selected_meta: list[dict[str, Any]] = []
    for it in selected_items:
        sid = str(it["stock_id"]).strip()
        name = str(it.get("name") or "").strip()
        mkt = str(it.get("type") or "twse").strip().lower()
        if mkt not in {"twse", "tpex"}:
            mkt = "twse"
        ind = chinese_industry_by_sid.get(sid) or str(it.get("industry") or "").strip() or None
        stock_basic_rows.append((sid, name, ind, None, mkt, now_iso))
        selected_meta.append({"stock_id": sid, "name": name, "type": mkt, "industry": ind})

    _upsert_batches(
        conn,
        """
        INSERT OR REPLACE INTO stock_basic (stock_id, name, industry, list_date, type, updated_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        stock_basic_rows,
    )
    if val_cols and val_rows:
        placeholders = ", ".join(["?"] * len(val_cols))
        cols_sql = ", ".join(val_cols)
        _upsert_batches(
            conn,
            f"INSERT OR REPLACE INTO valuation_snapshot ({cols_sql}) VALUES ({placeholders})",
            val_rows,
        )
    if theme_rows:
        _upsert_batches(
            conn,
            """
            INSERT OR REPLACE INTO stock_theme_cache
                (stock_id, name, industry, precise_group, hot_tags, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            theme_rows,
        )
    stats["valuation_snapshot_rows"] = len(val_rows)
    stats["stock_theme_cache_rows"] = len(theme_rows)

    # 1c. 8 quarters of real quarterly_eps
    eps_payload = _http_get_json(f"{PAGES_STATIC_BASE}/api_valuation_detail-index_quarters_8.json")
    eps_rows: list[tuple[Any, ...]] = []
    if isinstance(eps_payload, dict):
        for it in eps_payload.get("items", []):
            if not isinstance(it, dict):
                continue
            sid = str(it.get("stock_id") or "").strip()
            if sid not in selected_sids:
                continue
            for q in it.get("recent_quarters") or []:
                if not isinstance(q, dict):
                    continue
                d_str = str(q.get("date") or "").strip()[:10]
                eps_v = _to_finite_float(q.get("eps"))
                yr = q.get("year")
                qr = q.get("quarter")
                if not ISO_DATE_RE.match(d_str) or eps_v is None:
                    continue
                try:
                    yr_i = int(yr) if yr is not None else int(d_str[:4])
                    qr_i = int(qr) if qr is not None else ((int(d_str[5:7]) - 1) // 3 + 1)
                except (TypeError, ValueError):
                    continue
                eps_rows.append((d_str, sid, eps_v, eps_v, "pages_snapshot", yr_i, qr_i, now_iso))
    _upsert_batches(
        conn,
        """
        INSERT OR REPLACE INTO quarterly_eps
            (date, stock_id, eps_basic, eps_diluted, source, year, quarter, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        eps_rows,
    )
    stats["quarterly_eps_rows"] = len(eps_rows)

    # 1d. ETF basic + ETF holdings (58 tracked ETFs x 2 dates)
    etf_openapi_map: dict[str, dict[str, Any]] = {}
    openapi_etfs = _http_get_json(TWSE_OPENAPI_ETF_URL, verify=False, timeout=15.0)
    if isinstance(openapi_etfs, list):
        for row in openapi_etfs:
            if not isinstance(row, dict):
                continue
            eid = str(row.get("證券代號") or row.get("Code") or "").strip()
            if eid:
                etf_openapi_map[eid] = row

    etf_overview = _http_get_json(f"{PAGES_STATIC_BASE}/api_etf_overview.json")
    tracked_etf_ids: list[str] = []
    etf_basic_rows: list[tuple[Any, ...]] = []
    if isinstance(etf_overview, dict):
        for it in etf_overview.get("items", []):
            if not isinstance(it, dict):
                continue
            eid = str(it.get("etf_id") or "").strip()
            if not eid:
                continue
            tracked_etf_ids.append(eid)
            oa = etf_openapi_map.get(eid, {})
            name = str(it.get("name") or oa.get("證券簡稱") or eid).strip()
            full_name = str(oa.get("基金名稱") or oa.get("證券名稱") or name).strip()
            issuer = str(it.get("issuer") or oa.get("投信公司") or "").strip() or None
            fund_type = str(oa.get("標的指數") or oa.get("類型") or "").strip() or None
            is_active = 1 if bool(it.get("is_active")) else 0
            listed_date = str(oa.get("上市日期") or "").strip() or None
            units_out = _parse_float_comma(oa.get("已發行受益權單位總數"))
            etf_basic_rows.append(
                (eid, name, full_name, issuer, fund_type, is_active, 1, listed_date, units_out, now_iso)
            )
    if etf_basic_rows:
        _upsert_batches(
            conn,
            """
            INSERT OR REPLACE INTO etf_basic
                (etf_id, name, full_name, issuer, fund_type, is_active, is_domestic,
                 listed_date, units_outstanding, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            etf_basic_rows,
        )

    existing_etf_ids = {
        str(r[0])
        for r in conn.execute("SELECT DISTINCT etf_id FROM etf_holdings").fetchall()
        if r and r[0]
    }
    etfs_to_fetch = (
        [eid for eid in tracked_etf_ids if eid not in existing_etf_ids]
        if resume
        else list(tracked_etf_ids)
    )
    etf_holding_rows: list[tuple[Any, ...]] = []
    if etfs_to_fetch:
        def _fetch_etf_diff(eid: str) -> tuple[str, dict[str, Any] | None]:
            data = _http_get_json(f"{PAGES_STATIC_BASE}/api_etf_{eid}_diff.json", allow_404=True)
            return eid, data if isinstance(data, dict) else None

        with ThreadPoolExecutor(max_workers=8) as pool:
            futs = [pool.submit(_fetch_etf_diff, eid) for eid in etfs_to_fetch]
            for fut in as_completed(futs):
                eid, data = fut.result()
                if not data:
                    continue
                cur_d = str(data.get("as_of") or "").strip()[:10]
                prev_d = str(data.get("prev_date") or "").strip()[:10]
                for item in data.get("items") or []:
                    if not isinstance(item, dict):
                        continue
                    sid = str(item.get("stock_id") or "").strip()
                    if not sid:
                        continue
                    sname = str(item.get("stock_name") or "").replace("\n", " ").strip()
                    cur_sh = _to_finite_float(item.get("cur_shares"))
                    cur_wt = _to_finite_float(item.get("cur_weight_pct"))
                    if ISO_DATE_RE.match(cur_d) and cur_sh is not None and cur_sh > 0.0:
                        etf_holding_rows.append((cur_d, eid, sid, sname, cur_wt, cur_sh, now_iso))
                    prev_sh = _to_finite_float(item.get("prev_shares"))
                    prev_wt = _to_finite_float(item.get("prev_weight_pct"))
                    if ISO_DATE_RE.match(prev_d) and prev_sh is not None and prev_sh > 0.0:
                        etf_holding_rows.append((prev_d, eid, sid, sname, prev_wt, prev_sh, now_iso))
        if etf_holding_rows:
            _upsert_batches(
                conn,
                """
                INSERT OR REPLACE INTO etf_holdings
                    (date, etf_id, stock_id, stock_name, weight_pct, shares, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                etf_holding_rows,
            )
    stats["tracked_etfs"] = len(tracked_etf_ids)
    stats["etf_holdings_upserted"] = len(etf_holding_rows)

    # 1e. MOPSOV monthly revenue (24 months relative to latest_kline_date)
    ref_d = date.fromisoformat(latest_kline_date) if ISO_DATE_RE.match(latest_kline_date) else date.today()
    # Latest published revenue month is typically ref_d - 1 month
    rev_months: list[tuple[int, int]] = []
    cur_y, cur_m = ref_d.year, ref_d.month - 1
    if cur_m <= 0:
        cur_y -= 1
        cur_m = 12
    for _ in range(24):
        rev_months.append((cur_y, cur_m))
        cur_m -= 1
        if cur_m <= 0:
            cur_y -= 1
            cur_m = 12

    existing_rev_counts: dict[tuple[int, int], int] = {}
    if resume:
        for r in conn.execute(
            "SELECT revenue_year, revenue_month, COUNT(*) FROM monthly_revenue GROUP BY revenue_year, revenue_month"
        ).fetchall():
            if r[0] is not None and r[1] is not None:
                existing_rev_counts[(int(r[0]), int(r[1]))] = int(r[2])

    min_resume_rev = min(1500, max(10, int(len(selected_sids) * 0.7)))
    rev_tasks: list[tuple[str, int, int]] = []
    for y, m in rev_months:
        if resume and existing_rev_counts.get((y, m), 0) >= min_resume_rev:
            continue
        rev_tasks.append(("sii", y, m))
        rev_tasks.append(("otc", y, m))

    def _fetch_mopsov_csv(mkt: str, yr: int, mo: int) -> list[tuple[Any, ...]]:
        roc_y = yr - 1911
        url = MOPSOV_REV_URL.format(mkt=mkt, roc_y=roc_y, m=mo)
        time.sleep(0.15)
        raw = _http_get_bytes(url, verify=False, timeout=20.0)
        if not raw:
            return []
        text_body = None
        for enc in ("utf-8-sig", "cp950", "big5"):
            try:
                text_body = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        if not text_body:
            return []
        out_rows: list[tuple[Any, ...]] = []
        reader = csv.DictReader(io.StringIO(text_body))
        d_iso = f"{yr:04d}-{mo:02d}-01"
        for row in reader:
            if not isinstance(row, dict):
                continue
            sid = str(row.get("公司代號") or "").strip()
            if sid not in selected_sids:
                continue
            rev = _parse_float_comma(row.get("營業收入-當月營收"))
            if rev is None or rev < 0.0:
                continue
            yoy = _parse_float_comma(row.get("營業收入-去年同月增減(%)"))
            out_rows.append((d_iso, sid, rev, yr, mo, yoy, now_iso))
        return out_rows

    mops_rev_rows: list[tuple[Any, ...]] = []
    if rev_tasks:
        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = [pool.submit(_fetch_mopsov_csv, mkt, yr, mo) for mkt, yr, mo in rev_tasks]
            for fut in as_completed(futs):
                mops_rev_rows.extend(fut.result())
        if mops_rev_rows:
            _upsert_batches(
                conn,
                """
                INSERT OR REPLACE INTO monthly_revenue
                    (date, stock_id, revenue, revenue_year, revenue_month, yoy_pct, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                mops_rev_rows,
            )
    stats["mopsov_monthly_revenue_upserted"] = len(mops_rev_rows)

    return selected_meta, tracked_etf_ids, latest_kline_date, stats


# ---------------------------------------------------------------------------
# Phase 2: Per-stock Cloudflare Pages analysis.json
# ---------------------------------------------------------------------------


def _phase2_pages_analysis(
    conn: sqlite3.Connection,
    selected_meta: list[dict[str, Any]],
    *,
    resume: bool,
) -> dict[str, Any]:
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    skip_sids: set[str] = set()
    if resume:
        pe_sids = {str(r[0]) for r in conn.execute("SELECT DISTINCT stock_id FROM monthly_pe").fetchall()}
        chip_sids = {str(r[0]) for r in conn.execute("SELECT DISTINCT stock_id FROM daily_chip").fetchall()}
        cust_sids = {
            str(r[0]) for r in conn.execute("SELECT DISTINCT stock_id FROM custodian_shareholders").fetchall()
        }
        skip_sids = pe_sids & (chip_sids | cust_sids)

    todo_sids = [m["stock_id"] for m in selected_meta if m["stock_id"] not in skip_sids]

    def _fetch_one_analysis(sid: str) -> tuple[str, dict[str, Any] | None]:
        data = _http_get_json(f"{PAGES_STATIC_BASE}/api_stocks_{sid}_analysis.json", allow_404=True, timeout=20.0)
        return sid, data if isinstance(data, dict) else None

    pe_buf: list[tuple[Any, ...]] = []
    rev_buf: list[tuple[Any, ...]] = []
    cap_buf: list[tuple[Any, ...]] = []
    chip_buf: list[tuple[Any, ...]] = []
    cust_buf: list[tuple[Any, ...]] = []

    totals = {
        "analysis_fetched": 0,
        "analysis_skipped_resume": len(skip_sids),
        "monthly_pe_rows": 0,
        "daily_chip_rows": 0,
        "custodian_rows": 0,
        "capital_rows": 0,
        "revenue_fallback_rows": 0,
    }

    def _flush() -> None:
        if pe_buf:
            totals["monthly_pe_rows"] += _upsert_batches(
                conn,
                """
                INSERT OR REPLACE INTO monthly_pe (ym, stock_id, close_avg, ttm_eps, pe, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                pe_buf,
            )
            pe_buf.clear()
        if rev_buf:
            totals["revenue_fallback_rows"] += _upsert_batches(
                conn,
                """
                INSERT OR IGNORE INTO monthly_revenue
                    (date, stock_id, revenue, revenue_year, revenue_month, yoy_pct, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                rev_buf,
            )
            rev_buf.clear()
        if cap_buf:
            totals["capital_rows"] += _upsert_batches(
                conn,
                """
                INSERT OR REPLACE INTO stock_capital_snapshot
                    (date, stock_id, issued_common_shares, diluted_shares, source_name, source_url, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                cap_buf,
            )
            cap_buf.clear()
        if chip_buf:
            totals["daily_chip_rows"] += _upsert_batches(
                conn,
                """
                INSERT OR REPLACE INTO daily_chip
                    (date, stock_id, securities_trader_id, securities_trader, price, buy, sell)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                chip_buf,
            )
            chip_buf.clear()
        if cust_buf:
            totals["custodian_rows"] += _upsert_batches(
                conn,
                """
                INSERT OR REPLACE INTO custodian_shareholders
                    (date, stock_id, holding_shares_level, people, percent, unit)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                cust_buf,
            )
            cust_buf.clear()

    if todo_sids:
        with ThreadPoolExecutor(max_workers=12) as pool:
            futs = [pool.submit(_fetch_one_analysis, sid) for sid in todo_sids]
            completed = 0
            for fut in as_completed(futs):
                sid, data = fut.result()
                completed += 1
                if data:
                    totals["analysis_fetched"] += 1
                    val = data.get("valuation") or {}
                    if isinstance(val, dict):
                        for p in val.get("pe_history") or []:
                            if not isinstance(p, dict):
                                continue
                            ym = str(p.get("ym") or "").strip()
                            if len(ym) == 7 and ym[4] == "-":
                                pe_buf.append(
                                    (
                                        ym,
                                        sid,
                                        _to_finite_float(p.get("close_avg")),
                                        _to_finite_float(p.get("ttm_eps")),
                                        _to_finite_float(p.get("pe")),
                                        now_iso,
                                    )
                                )
                        for rv in val.get("revenue_history") or []:
                            if not isinstance(rv, dict):
                                continue
                            d_raw = str(rv.get("date") or "").strip()[:10]
                            rev_v = _to_finite_float(rv.get("revenue"))
                            if ISO_DATE_RE.match(d_raw) and rev_v is not None:
                                yr = int(d_raw[:4])
                                mo = int(d_raw[5:7])
                                rev_buf.append(
                                    (
                                        f"{yr:04d}-{mo:02d}-01",
                                        sid,
                                        rev_v,
                                        yr,
                                        mo,
                                        _to_finite_float(rv.get("yoy_pct")),
                                        now_iso,
                                    )
                                )
                        cap = val.get("capital")
                        if isinstance(cap, dict):
                            cap_d = str(cap.get("date") or "").strip()[:10]
                            issued = _to_finite_float(cap.get("issued_common_shares"))
                            diluted = _to_finite_float(cap.get("diluted_shares"))
                            if ISO_DATE_RE.match(cap_d) and issued is not None and issued > 0:
                                cap_buf.append(
                                    (
                                        cap_d,
                                        sid,
                                        issued,
                                        diluted,
                                        str(cap.get("source_name") or "pages_analysis"),
                                        str(cap.get("source_url") or f"{PAGES_STATIC_BASE}/api_stocks_{sid}_analysis.json"),
                                        now_iso,
                                    )
                                )

                    kb = data.get("key_branches") or {}
                    if isinstance(kb, dict):
                        for br in kb.get("branches") or []:
                            if not isinstance(br, dict):
                                continue
                            tid = str(br.get("securities_trader_id") or "").strip()
                            tname = str(br.get("securities_trader") or "").strip()
                            if not tid:
                                continue
                            for h in br.get("history") or []:
                                if not isinstance(h, dict):
                                    continue
                                d_h = str(h.get("date") or "").strip()[:10]
                                if not ISO_DATE_RE.match(d_h):
                                    continue
                                buy_lots = max(0, _parse_int_comma(h.get("buy")))
                                sell_lots = max(0, _parse_int_comma(h.get("sell")))
                                chip_buf.append((d_h, sid, tid, tname, None, buy_lots, sell_lots))

                    chip = data.get("chip") or {}
                    cust = chip.get("custodian") if isinstance(chip, dict) else None
                    if isinstance(cust, dict):
                        for dk, pk in (("current_date", "current_people"), ("previous_date", "previous_people")):
                            cd = str(cust.get(dk) or "").strip()[:10]
                            ppl = _parse_int_comma(cust.get(pk))
                            if ISO_DATE_RE.match(cd) and ppl > 0:
                                cust_buf.append((cd, sid, "17", ppl, 100.0, 0))

                if completed % 100 == 0:
                    _flush()
        _flush()

    return totals


# ---------------------------------------------------------------------------
# Phase 3: Yahoo Finance OHLCV + Adjusted + Indicators (equities + ETFs)
# ---------------------------------------------------------------------------


def _fetch_yahoo_stock_bundle(
    stock_id: str,
    market_hint: str | None,
    *,
    period1: int,
    period2: int,
) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]]]:
    time.sleep(random.uniform(0.03, 0.08))
    for sym in yahoo_symbols_for_stock(stock_id, market_hint):
        data = _http_get_json(
            YAHOO_CHART_URL.format(sym=sym),
            params={
                "period1": period1,
                "period2": period2,
                "interval": "1d",
                "events": "div,splits",
            },
            timeout=25.0,
            verify=True,
            max_retries=4,
            allow_404=True,
        )
        if not isinstance(data, dict):
            continue
        results = (data.get("chart") or {}).get("result")
        if not results or not isinstance(results[0], dict):
            continue
        res0 = results[0]
        ts_list = res0.get("timestamp") or []
        indicators = res0.get("indicators") or {}
        quotes = indicators.get("quote") or []
        adj_list = indicators.get("adjclose") or []
        if not ts_list or not quotes or not adj_list:
            continue
        q = quotes[0] if isinstance(quotes[0], dict) else {}
        adj_closes = adj_list[0].get("adjclose") if isinstance(adj_list[0], dict) else None
        if not adj_closes:
            continue

        opens = q.get("open") or []
        highs = q.get("high") or []
        lows = q.get("low") or []
        closes = q.get("close") or []
        vols = q.get("volume") or []

        events = res0.get("events") or {}
        div_by_date: dict[str, float] = {}
        for ev in (events.get("dividends") or {}).values():
            if not isinstance(ev, dict):
                continue
            ev_ts = ev.get("date")
            ev_amt = _to_finite_float(ev.get("amount"))
            if ev_ts is not None and ev_amt is not None and ev_amt >= 0.0:
                d_iso = unix_ts_to_taipei_iso(ev_ts)
                div_by_date[d_iso] = div_by_date.get(d_iso, 0.0) + ev_amt

        split_by_date: dict[str, float] = {}
        for ev in (events.get("splits") or {}).values():
            if not isinstance(ev, dict):
                continue
            ev_ts = ev.get("date")
            num = _to_finite_float(ev.get("numerator"))
            den = _to_finite_float(ev.get("denominator"))
            if ev_ts is not None and num is not None and den is not None and num > 0.0 and den > 0.0:
                d_iso = unix_ts_to_taipei_iso(ev_ts)
                split_by_date[d_iso] = num / den

        kline_by_date: dict[str, dict[str, Any]] = {}
        adj_by_date: dict[str, dict[str, Any]] = {}
        n_bars = min(len(ts_list), len(opens), len(highs), len(lows), len(closes), len(vols), len(adj_closes))
        for i in range(n_bars):
            ts = ts_list[i]
            if ts is None:
                continue
            o = _to_finite_float(opens[i])
            h = _to_finite_float(highs[i])
            l = _to_finite_float(lows[i])
            c = _to_finite_float(closes[i])
            v_sh = _to_finite_float(vols[i])
            if o is None or h is None or l is None or c is None or v_sh is None:
                continue
            if o <= 0.0 or h <= 0.0 or l <= 0.0 or c <= 0.0 or v_sh <= 0.0:
                continue
            vol_lots = int(v_sh // 1000.0)
            if vol_lots <= 0:
                continue
            d_iso = unix_ts_to_taipei_iso(ts)
            adj_row = sanitize_adjusted_row(
                stock_id,
                d_iso,
                adj_closes[i],
                dividend=div_by_date.get(d_iso, 0.0),
                split_ratio=split_by_date.get(d_iso, 1.0),
            )
            if adj_row is None:
                continue
            kline_by_date[d_iso] = {
                "date": d_iso,
                "stock_id": stock_id,
                "open": o,
                "high": h,
                "low": l,
                "close": c,
                "volume": vol_lots,
            }
            adj_by_date[d_iso] = adj_row

        if kline_by_date:
            k_clean, a_clean = sanitize_yahoo_spikes_paired(
                list(kline_by_date.values()),
                list(adj_by_date.values()),
            )
            k_with_ind = compute_kline_indicators(k_clean)
            return stock_id, k_with_ind, a_clean

    return stock_id, [], []


def _phase3_yahoo_kline(
    conn: sqlite3.Connection,
    selected_meta: list[dict[str, Any]],
    tracked_etf_ids: list[str],
    *,
    years: int,
    latest_kline_date: str,
    resume: bool,
) -> dict[str, Any]:
    ref_d = date.fromisoformat(latest_kline_date) if ISO_DATE_RE.match(latest_kline_date) else date.today()
    start_d = ref_d - timedelta(days=int(years) * 365 + 20)
    end_d = ref_d + timedelta(days=2)
    period1 = int(datetime(start_d.year, start_d.month, start_d.day, tzinfo=TAIPEI_TZ).timestamp())
    period2 = int(datetime(end_d.year, end_d.month, end_d.day, tzinfo=TAIPEI_TZ).timestamp())

    targets: list[tuple[str, str | None]] = [(m["stock_id"], m["type"]) for m in selected_meta]
    seen = {m["stock_id"] for m in selected_meta}
    for eid in tracked_etf_ids:
        if eid not in seen:
            targets.append((eid, "twse"))
            seen.add(eid)

    min_expected = 100 if years == 1 else 200
    skip_sids: set[str] = set()
    if resume:
        k_cnts = {
            str(r[0]): int(r[1])
            for r in conn.execute("SELECT stock_id, COUNT(*) FROM kline_technical GROUP BY stock_id").fetchall()
        }
        a_cnts = {
            str(r[0]): int(r[1])
            for r in conn.execute("SELECT stock_id, COUNT(*) FROM kline_adjusted_research GROUP BY stock_id").fetchall()
        }
        for sid, _ in targets:
            kc = k_cnts.get(sid, 0)
            ac = a_cnts.get(sid, 0)
            if kc >= min_expected and kc == ac:
                skip_sids.add(sid)

    todo = [(sid, mkt) for sid, mkt in targets if sid not in skip_sids]

    k_buf: list[tuple[Any, ...]] = []
    a_buf: list[tuple[Any, ...]] = []
    stats = {
        "symbols_requested": len(targets),
        "symbols_skipped_resume": len(skip_sids),
        "symbols_populated": 0,
        "symbols_empty": 0,
        "kline_rows_upserted": 0,
        "adjusted_rows_upserted": 0,
    }

    def _flush() -> None:
        if not k_buf and not a_buf:
            return
        k_written = 0
        a_written = 0
        try:
            if k_buf:
                k_written = _upsert_batches(
                    conn,
                    """
                    INSERT OR REPLACE INTO kline_technical
                        (date, stock_id, open, high, low, close, volume,
                         kd_k, kd_d, boll_upper, boll_mid, boll_lower, ma20, ma20_slope_pct)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    k_buf,
                    commit=False,
                )
            if a_buf:
                a_written = _upsert_batches(
                    conn,
                    """
                    INSERT OR REPLACE INTO kline_adjusted_research
                        (stock_id, date, adj_close, dividend, split_ratio)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    a_buf,
                    commit=False,
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        stats["kline_rows_upserted"] += k_written
        stats["adjusted_rows_upserted"] += a_written
        k_buf.clear()
        a_buf.clear()

    if todo:
        with ThreadPoolExecutor(max_workers=6) as pool:
            futs = [
                pool.submit(_fetch_yahoo_stock_bundle, sid, mkt, period1=period1, period2=period2)
                for sid, mkt in todo
            ]
            done_n = 0
            for fut in as_completed(futs):
                sid, k_rows, a_rows = fut.result()
                done_n += 1
                if k_rows and a_rows:
                    stats["symbols_populated"] += 1
                    for r in k_rows:
                        k_buf.append(
                            (
                                r["date"],
                                r["stock_id"],
                                r["open"],
                                r["high"],
                                r["low"],
                                r["close"],
                                int(r["volume"]),
                                r.get("kd_k"),
                                r.get("kd_d"),
                                r.get("boll_upper"),
                                r.get("boll_mid"),
                                r.get("boll_lower"),
                                r.get("ma20"),
                                r.get("ma20_slope_pct"),
                            )
                        )
                    for r in a_rows:
                        a_buf.append((r["stock_id"], r["date"], r["adj_close"], r["dividend"], r["split_ratio"]))
                else:
                    stats["symbols_empty"] += 1
                if done_n % 50 == 0:
                    _flush()
        _flush()

    return stats


# ---------------------------------------------------------------------------
# Phase 4: TWSE T86 + TPEx dailyTrade Institutional Backfill (SHARES)
# ---------------------------------------------------------------------------


def _fetch_twse_t86_date(d_iso: str, allowed_sids: set[str]) -> list[tuple[Any, ...]]:
    ymd = d_iso.replace("-", "")
    data = _http_get_json(
        TWSE_T86_URL,
        params={"response": "json", "date": ymd, "selectType": "ALLBUT0999"},
        timeout=20.0,
        verify=False,
        max_retries=3,
    )
    if not isinstance(data, dict) or str(data.get("stat") or "").upper() != "OK":
        return []
    rows = data.get("data") or []
    out: list[tuple[Any, ...]] = []
    for r in rows:
        if not isinstance(r, (list, tuple)) or len(r) < 17:
            continue
        sid = str(r[0]).strip()
        if sid not in allowed_sids:
            continue
        # Verified indices matching public_data_loader.py:139-156 (SHARES)
        f_buy = _parse_int_comma(r[2]) + _parse_int_comma(r[5])
        f_sell = _parse_int_comma(r[3]) + _parse_int_comma(r[6])
        t_buy = _parse_int_comma(r[8])
        t_sell = _parse_int_comma(r[9])
        ds_buy = _parse_int_comma(r[12])
        ds_sell = _parse_int_comma(r[13])
        dh_buy = _parse_int_comma(r[15])
        dh_sell = _parse_int_comma(r[16])
        out.append((d_iso, sid, "Foreign_Investor", f_buy, f_sell))
        out.append((d_iso, sid, "Investment_Trust", t_buy, t_sell))
        out.append((d_iso, sid, "Dealer_Self", ds_buy, ds_sell))
        out.append((d_iso, sid, "Dealer_Hedging", dh_buy, dh_sell))
    return out


def _fetch_tpex_inst_date(d_iso: str, allowed_sids: set[str]) -> list[tuple[Any, ...]]:
    ymd_slash = d_iso.replace("-", "/")
    data = _http_get_json(
        TPEX_INST_URL,
        params={"type": "Daily", "sect": "EW", "date": ymd_slash},
        timeout=20.0,
        verify=False,
        max_retries=3,
    )
    if not isinstance(data, dict) or str(data.get("stat") or "").lower() != "ok":
        return []
    tables = data.get("tables") or []
    rows = tables[0].get("data") if tables and isinstance(tables[0], dict) else []
    out: list[tuple[Any, ...]] = []
    for r in rows or []:
        if not isinstance(r, (list, tuple)) or len(r) < 19:
            continue
        sid = str(r[0]).strip()
        if sid not in allowed_sids:
            continue
        # Verified indices matching public_data_loader.py:177-212 (SHARES)
        f_buy = _parse_int_comma(r[8])
        f_sell = _parse_int_comma(r[9])
        t_buy = _parse_int_comma(r[11])
        t_sell = _parse_int_comma(r[12])
        ds_buy = _parse_int_comma(r[14])
        ds_sell = _parse_int_comma(r[15])
        dh_buy = _parse_int_comma(r[17])
        dh_sell = _parse_int_comma(r[18])
        out.append((d_iso, sid, "Foreign_Investor", f_buy, f_sell))
        out.append((d_iso, sid, "Investment_Trust", t_buy, t_sell))
        out.append((d_iso, sid, "Dealer_Self", ds_buy, ds_sell))
        out.append((d_iso, sid, "Dealer_Hedging", dh_buy, dh_sell))
    return out


def _phase4_institutional_backfill(
    conn: sqlite3.Connection,
    selected_meta: list[dict[str, Any]],
    *,
    inst_days: int,
    resume: bool,
) -> dict[str, Any]:
    if inst_days <= 0:
        return {"requested_days": 0, "skipped": True, "rows_upserted": 0}

    allowed_sids = {m["stock_id"] for m in selected_meta}
    twse_sids = {m["stock_id"] for m in selected_meta if m["type"] == "twse"}
    tpex_sids = {m["stock_id"] for m in selected_meta if m["type"] == "tpex"}

    anchor_dates = [
        str(r[0])[:10]
        for r in conn.execute(
            """
            SELECT DISTINCT date FROM kline_technical
            WHERE stock_id IN ('2330', '2317', '2454', '8358')
            ORDER BY date DESC LIMIT ?
            """,
            (inst_days,),
        ).fetchall()
    ]
    if len(anchor_dates) < inst_days:
        anchor_dates = [
            str(r[0])[:10]
            for r in conn.execute(
                "SELECT DISTINCT date FROM kline_technical ORDER BY date DESC LIMIT ?",
                (inst_days,),
            ).fetchall()
        ]
    target_dates = sorted(set(d for d in anchor_dates if ISO_DATE_RE.match(d)), reverse=True)[:inst_days]

    skip_dates: set[str] = set()
    if resume and target_dates:
        existing_counts = {
            str(r[0])[:10]: int(r[1])
            for r in conn.execute(
                "SELECT date, COUNT(DISTINCT stock_id) FROM institutional_daily GROUP BY date"
            ).fetchall()
        }
        threshold = min(1500, max(1, int(len(allowed_sids) * 0.75)))
        for d_iso in target_dates:
            if existing_counts.get(d_iso, 0) >= threshold:
                skip_dates.add(d_iso)

    todo_dates = [d for d in target_dates if d not in skip_dates]
    stats = {
        "requested_days": inst_days,
        "trading_dates_selected": len(target_dates),
        "dates_skipped_resume": len(skip_dates),
        "dates_fetched": 0,
        "rows_upserted": 0,
    }

    buf: list[tuple[Any, ...]] = []
    for idx, d_iso in enumerate(todo_dates, start=1):
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_twse = pool.submit(_fetch_twse_t86_date, d_iso, twse_sids) if twse_sids else None
            f_tpex = pool.submit(_fetch_tpex_inst_date, d_iso, tpex_sids) if tpex_sids else None
            if f_twse is not None:
                buf.extend(f_twse.result())
            if f_tpex is not None:
                buf.extend(f_tpex.result())
        stats["dates_fetched"] += 1
        if idx % 5 == 0 or idx == len(todo_dates):
            stats["rows_upserted"] += _upsert_batches(
                conn,
                """
                INSERT OR REPLACE INTO institutional_daily (date, stock_id, name, buy, sell)
                VALUES (?, ?, ?, ?, ?)
                """,
                buf,
            )
            buf.clear()
        time.sleep(0.55)

    return stats


# ---------------------------------------------------------------------------
# Phase 5: Parity self-check & SQLite WAL-clean finalization
# ---------------------------------------------------------------------------


def _phase5_parity_and_finalize(
    conn: sqlite3.Connection,
    selected_sids: set[str],
) -> dict[str, Any]:
    parity_results: dict[str, Any] = {}
    all_ok = True

    for sid in PRIORITY_BENCHMARK_STOCKS:
        if sid not in selected_sids:
            continue
        pages_kline = _http_get_json(f"{PAGES_STATIC_BASE}/api_stocks_{sid}_kline_limit_360_tf_D.json", allow_404=True)
        if not isinstance(pages_kline, dict) or not pages_kline.get("bars"):
            parity_results[sid] = {"status": "pages_unavailable"}
            continue
        pages_bars = {
            str(b["date"])[:10]: b
            for b in pages_kline["bars"]
            if isinstance(b, dict) and b.get("date")
        }
        db_rows = conn.execute(
            "SELECT date, close, volume, ma20 FROM kline_technical WHERE stock_id = ? ORDER BY date",
            (sid,),
        ).fetchall()
        db_map = {str(r[0])[:10]: (float(r[1]), float(r[2]), r[3]) for r in db_rows}
        overlap = sorted(set(pages_bars.keys()) & set(db_map.keys()))
        if not overlap:
            parity_results[sid] = {"status": "no_overlap"}
            all_ok = False
            continue

        close_rel_diffs: list[float] = []
        lot_ratios: list[float] = []
        ma20_rel_diffs: list[float] = []
        for d_iso in overlap:
            pb = pages_bars[d_iso]
            dc, dv, dma = db_map[d_iso]
            pc = _to_finite_float(pb.get("close"))
            pv = _to_finite_float(pb.get("volume"))
            if pc and pc > 0:
                close_rel_diffs.append(abs(dc - pc) / pc)
            if pv and pv > 0 and dv > 0:
                lot_ratios.append(dv / pv)
        for d_iso in overlap[-60:]:
            pb = pages_bars[d_iso]
            _, _, dma = db_map[d_iso]
            pma = _to_finite_float(pb.get("ma20"))
            if dma is not None and pma and pma > 0:
                ma20_rel_diffs.append(abs(float(dma) - pma) / pma)

        max_close_rel = max(close_rel_diffs) if close_rel_diffs else None
        med_lot_ratio = float(np.median(lot_ratios)) if lot_ratios else None
        max_ma20_rel = max(ma20_rel_diffs) if ma20_rel_diffs else None

        close_ok = max_close_rel is not None and max_close_rel <= 0.005
        vol_ok = med_lot_ratio is not None and (0.75 <= med_lot_ratio <= 1.15)
        ma20_ok = (max_ma20_rel is None) or (max_ma20_rel <= 0.005)
        ex_div_check = None
        if sid == "2603":
            row_2603 = conn.execute(
                "SELECT dividend FROM kline_adjusted_research WHERE stock_id = '2603' AND date = '2026-06-17'"
            ).fetchone()
            if row_2603 is not None:
                ex_div_check = bool(float(row_2603[0] or 0.0) > 0.0)
                if not ex_div_check:
                    all_ok = False

        passed = bool(close_ok and vol_ok and ma20_ok and (ex_div_check is not False))
        if not passed:
            all_ok = False
        parity_results[sid] = {
            "status": "pass" if passed else "fail",
            "overlap_dates": len(overlap),
            "close_max_rel_diff": round(max_close_rel, 6) if max_close_rel is not None else None,
            "median_lot_ratio": round(med_lot_ratio, 4) if med_lot_ratio is not None else None,
            "ma20_max_rel_diff": round(max_ma20_rel, 6) if max_ma20_rel is not None else None,
            "ex_div_2026_06_17_verified": ex_div_check,
        }

    # Finalize SQLite cleanly: checkpoint WAL -> DELETE journal -> quick_check
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.execute("PRAGMA journal_mode=DELETE")
    qc_rows = conn.execute("PRAGMA quick_check").fetchall()
    qc_ok = len(qc_rows) == 1 and str(qc_rows[0][0]).lower() == "ok"

    counts = {
        "stock_basic": int(conn.execute("SELECT COUNT(*) FROM stock_basic").fetchone()[0] or 0),
        "kline_technical_rows": int(conn.execute("SELECT COUNT(*) FROM kline_technical").fetchone()[0] or 0),
        "kline_technical_stocks": int(
            conn.execute("SELECT COUNT(DISTINCT stock_id) FROM kline_technical").fetchone()[0] or 0
        ),
        "kline_adjusted_rows": int(conn.execute("SELECT COUNT(*) FROM kline_adjusted_research").fetchone()[0] or 0),
        "institutional_daily_rows": int(conn.execute("SELECT COUNT(*) FROM institutional_daily").fetchone()[0] or 0),
        "daily_chip_rows": int(conn.execute("SELECT COUNT(*) FROM daily_chip").fetchone()[0] or 0),
        "monthly_pe_rows": int(conn.execute("SELECT COUNT(*) FROM monthly_pe").fetchone()[0] or 0),
        "monthly_revenue_rows": int(conn.execute("SELECT COUNT(*) FROM monthly_revenue").fetchone()[0] or 0),
        "quarterly_eps_rows": int(conn.execute("SELECT COUNT(*) FROM quarterly_eps").fetchone()[0] or 0),
        "etf_holdings_rows": int(conn.execute("SELECT COUNT(*) FROM etf_holdings").fetchone()[0] or 0),
        "custodian_rows": int(conn.execute("SELECT COUNT(*) FROM custodian_shareholders").fetchone()[0] or 0),
    }

    return {
        "parity_all_pass": bool(all_ok),
        "parity_by_stock": parity_results,
        "quick_check": "ok" if qc_ok else str(qc_rows),
        "quick_check_ok": qc_ok,
        "table_counts": counts,
    }


# ---------------------------------------------------------------------------
# CLI entrypoint
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Fetch a real historical Taiwan market SQLite research dataset from "
            "Cloudflare Pages static API, Yahoo Finance, MOPSOV, and TWSE/TPEx."
        )
    )
    parser.add_argument(
        "--output-db",
        required=True,
        help="Destination SQLite file path (e.g., /tmp/twn_stock_research/market_history.db).",
    )
    parser.add_argument(
        "--max-stocks",
        type=int,
        default=None,
        help="Optional cap on number of 4-digit equities (>= 1). Prioritizes 2330/8358/2603.",
    )
    parser.add_argument(
        "--years",
        type=int,
        default=10,
        help="Years of Yahoo Finance daily OHLCV + adjusted history to fetch (>= 1, default: 10).",
    )
    parser.add_argument(
        "--inst-days",
        type=int,
        default=120,
        help="Recent trading days of TWSE T86 + TPEx institutional flows to backfill (>= 0, default: 120).",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        default=False,
        help="Skip already-populated stocks/dates/months in an existing output DB.",
    )
    parser.add_argument(
        "--allow-repo-db",
        action="store_true",
        default=False,
        help="Explicitly allow overwriting repository root chip_strategy.db (refused by default).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    # Mandatory pre-open safety guards (BEFORE any mkdir / DB open / network call)
    try:
        out_path = _guard_output_db_path(args.output_db, allow_repo_db=bool(args.allow_repo_db))
        _validate_cli_bounds(max_stocks=args.max_stocks, years=args.years, inst_days=args.inst_days)
    except (ValueError, PermissionError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    t0 = time.monotonic()
    conn = _init_target_database(out_path)
    try:
        selected_meta, tracked_etf_ids, latest_kline_date, p1_stats = _phase1_bulk_metadata(
            conn,
            max_stocks=args.max_stocks,
            resume=bool(args.resume),
        )
        p2_stats = _phase2_pages_analysis(conn, selected_meta, resume=bool(args.resume))
        p3_stats = _phase3_yahoo_kline(
            conn,
            selected_meta,
            tracked_etf_ids,
            years=int(args.years),
            latest_kline_date=latest_kline_date,
            resume=bool(args.resume),
        )
        p4_stats = _phase4_institutional_backfill(
            conn,
            selected_meta,
            inst_days=int(args.inst_days),
            resume=bool(args.resume),
        )
        selected_sids = {m["stock_id"] for m in selected_meta}
        p5_stats = _phase5_parity_and_finalize(conn, selected_sids)
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()

    elapsed_s = round(time.monotonic() - t0, 2)
    summary = {
        "output_db": str(out_path),
        "elapsed_seconds": elapsed_s,
        "phase1_metadata": p1_stats,
        "phase2_analysis": p2_stats,
        "phase3_yahoo_kline": p3_stats,
        "phase4_institutional": p4_stats,
        "phase5_verification": p5_stats,
    }
    print(json.dumps(summary, ensure_ascii=False, allow_nan=False, indent=2))
    return 0 if p5_stats.get("quick_check_ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
