"""Unified strictly read-only multi-strategy historical regression & accuracy engine.

Evaluates all 22 canonical stock-selection strategies (Strategy Lab v9 9 families /
28 variants + market_view, plus all 12 screeners/rankers/composites) point-in-time
against realized Taiwan market outcomes across T+1 (close-to-close, overnight gap,
executable open-to-close), T+3, T+5, T+10, T+20, and managed exits.

Pure numpy / pandas / SQLAlchemy / Python stdlib only (no scipy / sklearn /
statsmodels / pytest; zero imports from scripts.*).
"""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import OrderedDict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import hashlib
import math
from pathlib import Path
import re
import sqlite3
from typing import Any, Iterable, Sequence

import numpy as np
import pandas as pd
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from backend.services import pattern_ranker, strategy_lab
from backend.services.branch_classifier import (
    key_branch_stocks,
    next_day_pressure_stocks,
    swing_main_stocks,
)
from backend.services.entry_signal import build_entry_signals
from backend.services.etf_holdings_loader import etf_recommendations
from backend.services.pattern_detector import detect_all_rule
from backend.services.screening_engine import (
    _quarter_available_after,
    _revenue_available_after,
    screening_high_risk,
    screening_rising_storm,
    screening_seven_factors,
    screening_triple_confirmation,
)
from backend.services.valuation_engine import TIERS as VALUATION_TIERS
from backend.services.valuation_engine import evaluate_valuation_pit


SCHEMA_VERSION = "strategy-regression-v1"
WARMUP_CALENDAR_DAYS = 420
PATTERN_RANKINGS_WARMUP_CALENDAR_DAYS = 1650
DEFAULT_HORIZONS: tuple[int, ...] = (1, 3, 5, 10, 20)

BUY_COMMISSION_PCT = strategy_lab.BUY_COMMISSION_PCT
SELL_COMMISSION_PCT = strategy_lab.SELL_COMMISSION_PCT
SELL_TAX_PCT = strategy_lab.SELL_TAX_PCT
SLIPPAGE_BPS_PER_SIDE = strategy_lab.SLIPPAGE_BPS_PER_SIDE
ROUND_TRIP_COST_PCT = strategy_lab.ROUND_TRIP_COST_PCT
ADDITIONAL_STRESS_COST_PCT = strategy_lab.ADDITIONAL_STRESS_COST_PCT
RESEARCH_MAX_CONSECUTIVE_GAP_DAYS = strategy_lab.RESEARCH_MAX_CONSECUTIVE_GAP_DAYS
RESEARCH_MAX_ABS_RAW_RETURN_PCT = strategy_lab.RESEARCH_MAX_ABS_RAW_RETURN_PCT
RESEARCH_MIN_POST_DISCONTINUITY_BARS = strategy_lab.RESEARCH_MIN_POST_DISCONTINUITY_BARS

STRATEGY_LAB_FAMILY_IDS: tuple[str, ...] = (
    "strategy_lab:breakout",
    "strategy_lab:boll_squeeze",
    "strategy_lab:ma20_pullback",
    "strategy_lab:floor_reversal",
    "strategy_lab:distribution_warning",
    "strategy_lab:persistent_momentum",
    "strategy_lab:signed_volume_continuation",
    "strategy_lab:trend_filtered_reversion",
    "strategy_lab:annual_high_proximity",
)
STRATEGY_LAB_MARKET_VIEW_ID = "strategy_lab:market_view"
SCREENER_STRATEGY_IDS: tuple[str, ...] = (
    "rising_storm",
    "high_risk",
    "triple_confirmation",
    "seven_factors",
    "generate_signal",
    "pattern_rankings",
    "next_day_pressure",
    "swing_main",
    "key_branch",
    "entry_signal",
    "valuation_engine",
    "etf_recommendations",
)
CANONICAL_STRATEGY_IDS: tuple[str, ...] = (
    *STRATEGY_LAB_FAMILY_IDS,
    STRATEGY_LAB_MARKET_VIEW_ID,
    *SCREENER_STRATEGY_IDS,
)

STRATEGY_METADATA: dict[str, tuple[str, str, str]] = {
    "strategy_lab:breakout": ("Strategy Lab — 量價突破", "strategy_lab", "long"),
    "strategy_lab:boll_squeeze": ("Strategy Lab — 布林窄帶突破", "strategy_lab", "long"),
    "strategy_lab:ma20_pullback": ("Strategy Lab — 月線拉回", "strategy_lab", "long"),
    "strategy_lab:floor_reversal": ("Strategy Lab — 地板股反轉", "strategy_lab", "long"),
    "strategy_lab:distribution_warning": ("Strategy Lab — 高檔量價轉弱警示", "strategy_lab", "avoid"),
    "strategy_lab:persistent_momentum": ("Strategy Lab — 報酬持續性動能", "strategy_lab", "long"),
    "strategy_lab:signed_volume_continuation": ("Strategy Lab — Signed-Volume 延續", "strategy_lab", "long"),
    "strategy_lab:trend_filtered_reversion": ("Strategy Lab — 上升趨勢短線超跌", "strategy_lab", "long"),
    "strategy_lab:annual_high_proximity": ("Strategy Lab — 年度高點附近趨勢", "strategy_lab", "long"),
    "strategy_lab:market_view": ("Strategy Lab — 全市場盤面多空分數", "strategy_lab", "directional"),
    "rising_storm": ("飆風向上股", "screener", "long"),
    "high_risk": ("高危險出貨股", "screener", "avoid"),
    "triple_confirmation": ("三重客觀驗證", "screener", "long"),
    "seven_factors": ("七因子多空篩選", "screener", "long"),
    "generate_signal": ("七因子整合買賣訊號", "composite", "directional"),
    "pattern_rankings": ("技術型態排行（含加權綜合）", "ranker", "directional"),
    "next_day_pressure": ("隔日賣壓股", "branch", "avoid"),
    "swing_main": ("波段主力佈局", "branch", "long"),
    "key_branch": ("關鍵分點買超", "branch", "long"),
    "entry_signal": ("綜合建倉進場訊號", "composite", "ranked"),
    "valuation_engine": ("六階前瞻估值引擎", "valuation", "ranked"),
    "etf_recommendations": ("ETF 盤面匹配推薦", "etf", "ranked"),
}

COVERAGE_TABLE_SPECS: tuple[tuple[str, str | None, str | None], ...] = (
    ("stock_basic", "stock_id", None),
    ("kline_technical", "stock_id", "date"),
    ("kline_adjusted_research", "stock_id", "date"),
    ("daily_chip", "stock_id", "date"),
    ("institutional_daily", "stock_id", "date"),
    ("custodian_shareholders", "stock_id", "date"),
    ("monthly_revenue", "stock_id", "date"),
    ("quarterly_eps", "stock_id", "date"),
    ("monthly_pe", "stock_id", "ym"),
    ("stock_capital_snapshot", "stock_id", "date"),
    ("etf_holdings", "stock_id", "date"),
    ("etf_basic", None, None),
    ("stock_theme_cache", "stock_id", None),
    ("branch_point_nature", None, None),
    ("valuation_snapshot", "stock_id", "as_of"),
    ("company_profile_cache", "stock_id", None),
)

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_GENERATE_SIGNAL_SPEC: dict[str, tuple[float, str, bool, tuple[str, ...]]] = {
    "strong_buy": (3.0, "long", True, ("all_buy",)),
    "normal_buy": (2.0, "long", True, ("all_buy",)),
    "observe_buy": (1.0, "long", True, ("all_buy",)),
    "neutral": (0.0, "long", False, ()),
    "normal_sell": (-2.0, "avoid", True, ("all_sell",)),
    "strong_sell": (-3.0, "avoid", True, ("all_sell",)),
}

# Compute-budget thresholds for deterministic stride guard on multi-year / full-market DBs.
# Small/short windows (<= _SCREENER_STRIDE_TRIGGER_DATES AND <= _SCREENER_WORK_TRIGGER stock-dates)
# always run at sampling_stride=1; larger multi-year or wide-universe windows deterministically
# stride to [min_strided_dates, hard_max_dates] while disclosing sampling_stride & total_window_dates.
_SCREENER_STRIDE_TRIGGER_DATES = 120
_SCREENER_WORK_TRIGGER = 800
_SCREENER_MIN_STRIDED_DATES = 5
_ETF_STRIDE_TRIGGER_DATES = 45
_PATTERN_STOCK_DATE_BUDGET = 12_000
_PATTERN_HARD_MAX_DATES = 10
_VALUATION_ENTRY_STOCK_DATE_BUDGET = 20_000
_VALUATION_ENTRY_HARD_MAX_DATES = 8
_HEAVY_SCREENER_STOCK_DATE_BUDGET = 20_000
_HEAVY_SCREENER_HARD_MAX_DATES = 8
_LIGHT_SCREENER_STOCK_DATE_BUDGET = 30_000
_LIGHT_SCREENER_HARD_MAX_DATES = 10


# ---------------------------------------------------------------------------
# Precision, sanitization, date validation & read-only SQLite helpers
# ---------------------------------------------------------------------------


def _clean_float(value: Any, digits: int) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(num):
        return None
    rounded = round(num, digits)
    return 0.0 if rounded == 0.0 else rounded


def _safe_array_mean(arr: np.ndarray) -> float | None:
    if arr.size == 0:
        return None
    with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
        val = float(arr.mean())
        if math.isfinite(val):
            return val
        val = float((arr / float(arr.size)).sum())
        return val if math.isfinite(val) else None


def _sanitize_json(value: Any) -> Any:
    """Recursively normalize values for strict allow_nan=False JSON without re-rounding finite floats."""
    if isinstance(value, dict):
        return {str(k): _sanitize_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_json(v) for v in value]
    if isinstance(value, (bool, np.bool_)):
        return bool(value)
    if isinstance(value, (int, np.integer)):
        return int(value)
    if isinstance(value, (float, np.floating)):
        num = float(value)
        if not math.isfinite(num):
            return None
        return 0.0 if num == 0.0 else num
    if isinstance(value, pd.Timestamp):
        if pd.isna(value):
            return None
        return value.date().isoformat()
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if value is None:
        return None
    if not isinstance(value, (str, bytes)):
        try:
            missing = pd.isna(value)
            if isinstance(missing, (bool, np.bool_)) and bool(missing):
                return None
        except (TypeError, ValueError):
            pass
    return value


def _parse_strict_iso_date(value: str | date | datetime | None, field_name: str) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if not isinstance(value, str):
        raise ValueError(f"Invalid {field_name} date {value!r}: expected YYYY-MM-DD")
    raw = value.strip()
    if not _ISO_DATE_RE.match(raw):
        raise ValueError(f"Invalid {field_name} date {value!r}: expected YYYY-MM-DD")
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError(f"Invalid {field_name} calendar date {value!r}: {exc}") from exc


def _canonical_date_str(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        s = value.strip()
        if len(s) >= 10 and s[4] == "-" and s[7] == "-":
            return s[:10]
        return None
    if isinstance(value, pd.Timestamp):
        if pd.isna(value):
            return None
        return value.date().isoformat()
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    s = str(value).strip()[:10]
    if len(s) == 10 and s[4] == "-" and s[7] == "-":
        return s
    return None


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _snapshot_sqlite_hashes(database: Path) -> dict[str, str | None]:
    wal_path = database.with_name(f"{database.name}-wal")
    shm_path = database.with_name(f"{database.name}-shm")
    return {
        "db": _sha256_file(database),
        "wal": _sha256_file(wal_path) if wal_path.is_file() else None,
        "shm": _sha256_file(shm_path) if shm_path.is_file() else None,
    }


def create_read_only_engine(database_path: str | Path):
    """Open SQLite strictly read-only with PRAGMA query_only=ON and NullPool.

    Uses ?mode=ro&immutable=1 when no non-empty -wal sidecar exists (preventing
    any -wal/-shm sidecar creation), and ?mode=ro when a non-empty -wal exists
    so WAL-committed rows remain readable without checkpointing/mutating files.
    """
    path = Path(database_path).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"SQLite database does not exist: {path}")
    wal_path = path.with_name(f"{path.name}-wal")
    has_nonempty_wal = wal_path.is_file() and wal_path.stat().st_size > 0
    uri = f"{path.as_uri()}?mode=ro" if has_nonempty_wal else f"{path.as_uri()}?mode=ro&immutable=1"

    def connect() -> sqlite3.Connection:
        conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
        try:
            conn.execute("PRAGMA query_only=ON")
            row = conn.execute("PRAGMA query_only").fetchone()
            if not row or int(row[0] or 0) != 1:
                raise RuntimeError("SQLite refused to enable PRAGMA query_only=ON")
            # In-memory read-only cache/temp tuning (never touches disk or creates sidecars).
            conn.execute("PRAGMA cache_size=-32768")
            conn.execute("PRAGMA temp_store=MEMORY")
            # Fail fast on corrupt / non-SQLite files.
            conn.execute("SELECT name FROM sqlite_master LIMIT 1").fetchall()
        except Exception:
            conn.close()
            raise
        return conn

    return create_engine("sqlite+pysqlite://", creator=connect, poolclass=NullPool)


class _CachedMappingsResult:
    """Lightweight read-only mappings view over cached SQLAlchemy Row tuples."""

    __slots__ = ("_rows",)

    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return [r._mapping for r in self._rows]

    def fetchall(self) -> list[Any]:
        return [r._mapping for r in self._rows]

    def first(self) -> Any:
        return self._rows[0]._mapping if self._rows else None

    def fetchone(self) -> Any:
        return self._rows[0]._mapping if self._rows else None

    def __iter__(self):
        for r in self._rows:
            yield r._mapping


class _CachedScalarsResult:
    """Lightweight read-only scalars view over cached SQLAlchemy Row tuples."""

    __slots__ = ("_rows",)

    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return [r[0] for r in self._rows]

    def first(self) -> Any:
        return self._rows[0][0] if self._rows else None

    def __iter__(self):
        for r in self._rows:
            yield r[0]


class _CachedQueryResult:
    """Lightweight read-only result proxy supporting common SQLAlchemy fetch methods."""

    __slots__ = ("_rows", "_pos")

    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows
        self._pos = 0

    def fetchall(self) -> list[Any]:
        out = self._rows[self._pos :]
        self._pos = len(self._rows)
        return list(out)

    def all(self) -> list[Any]:
        return self.fetchall()

    def fetchone(self) -> Any:
        if self._pos >= len(self._rows):
            return None
        row = self._rows[self._pos]
        self._pos += 1
        return row

    def first(self) -> Any:
        return self._rows[0] if self._rows else None

    def scalar(self) -> Any:
        row = self.fetchone()
        return row[0] if row is not None else None

    def scalar_one(self) -> Any:
        if len(self._rows) != 1:
            raise RuntimeError(f"Expected exactly 1 row, got {len(self._rows)}")
        return self._rows[0][0]

    def scalar_one_or_none(self) -> Any:
        if not self._rows:
            return None
        if len(self._rows) > 1:
            raise RuntimeError(f"Expected at most 1 row, got {len(self._rows)}")
        return self._rows[0][0]

    def scalars(self) -> _CachedScalarsResult:
        return _CachedScalarsResult(self._rows)

    def mappings(self) -> _CachedMappingsResult:
        return _CachedMappingsResult(self._rows)

    def __iter__(self):
        return iter(self._rows)


class _CachedReadOnlySession:
    """Bounded LRU SELECT/PRAGMA query cache scoped to one immutable read-only regression run.

    Eliminates duplicate SQLite table scans when aligned screeners query the exact same
    as_of date (e.g. rising_storm / high_risk / seven_factors / generate_signal / key_branch
    / entry_signal) while enforcing strict memory caps for 2,001-stock × 10y databases.
    """

    def __init__(
        self,
        db: Session,
        *,
        max_entries: int = 512,
        max_rows_per_query: int = 100_000,
        max_total_rows: int = 600_000,
    ) -> None:
        self._db = db
        self._max_entries = max_entries
        self._max_rows_per_query = max_rows_per_query
        self._max_total_rows = max_total_rows
        self._cache: OrderedDict[tuple[str, tuple[Any, ...], tuple[tuple[str, Any], ...]], list[Any]] = OrderedDict()
        self._total_rows = 0

    @staticmethod
    def _freeze_val(val: Any) -> Any:
        t = type(val)
        if t is float:
            if math.isnan(val):
                raise TypeError("nan param")
            return (float, val, math.copysign(1.0, val))
        if t in (str, int, bool, bytes, type(None), date, datetime):
            return (t, val)
        if t in (list, tuple):
            return (t, tuple(_CachedReadOnlySession._freeze_val(x) for x in val))
        if t in (set, frozenset):
            return (
                t,
                tuple(sorted((_CachedReadOnlySession._freeze_val(x) for x in val), key=repr)),
            )
        raise TypeError("unhashable param")

    def execute(self, statement: Any, params: Any = None, *args: Any, **kwargs: Any) -> Any:
        if self._max_entries <= 0:
            return self._db.execute(statement, params, *args, **kwargs)
        sql_raw = getattr(statement, "text", None)
        if args or kwargs or not isinstance(sql_raw, str):
            return self._db.execute(statement, params, *args, **kwargs)
        sql_up = sql_raw.lstrip().upper()
        is_select = sql_up.startswith("SELECT") and len(sql_up) > 6 and sql_up[6].isspace()
        is_with = sql_up.startswith("WITH") and len(sql_up) > 4 and sql_up[4].isspace()
        is_pragma_ti = sql_up.startswith("PRAGMA TABLE_INFO(")
        if not (is_select or is_with or is_pragma_ti):
            return self._db.execute(statement, params)
        try:
            bps = getattr(statement, "_bindparams", None)
            bound_items: list[Any] = []
            if bps:
                for k, bp in sorted(bps.items()):
                    if getattr(bp, "callable", None) is not None:
                        raise TypeError("callable bindparam")
                    bp_val = getattr(bp, "value", None)
                    bp_req = bool(getattr(bp, "required", True))
                    bp_exp = bool(getattr(bp, "expanding", False))
                    bp_type_obj = getattr(bp, "type", None)
                    bp_type_name = type(bp_type_obj).__name__
                    if bp_val is not None or (not bp_req) or bp_exp or bp_type_name != "NullType":
                        bound_items.append(
                            (
                                str(k),
                                bp_req,
                                bp_exp,
                                type(bp_type_obj),
                                repr(bp_type_obj),
                                self._freeze_val(bp_val),
                            )
                        )
            bound_key = tuple(bound_items)
            if params is None:
                p_key: tuple[tuple[str, Any], ...] = ()
            elif isinstance(params, dict):
                p_key = tuple(sorted((str(k), self._freeze_val(v)) for k, v in params.items()))
            else:
                return self._db.execute(statement, params)
        except TypeError:
            return self._db.execute(statement, params)

        key = (sql_raw, bound_key, p_key)
        cached = self._cache.get(key)
        if cached is not None:
            self._cache.move_to_end(key)
            return _CachedQueryResult(cached)

        res = self._db.execute(statement, params)
        rows = res.fetchall()
        n_rows = len(rows)
        if self._max_entries > 0 and n_rows <= self._max_rows_per_query:
            while self._cache and (
                len(self._cache) >= self._max_entries or self._total_rows + n_rows > self._max_total_rows
            ):
                _, evicted = self._cache.popitem(last=False)
                self._total_rows -= len(evicted)
            if self._total_rows + n_rows <= self._max_total_rows:
                self._cache[key] = rows
                self._total_rows += n_rows
        return _CachedQueryResult(rows)

    def clear(self) -> None:
        self._cache.clear()
        self._total_rows = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self._db, name)


def _inspect_schema(db: Session) -> tuple[set[str], dict[str, set[str]]]:
    rows = db.execute(text("SELECT name FROM sqlite_master WHERE type='table'")).fetchall()
    existing_tables = {str(r[0]) for r in rows if r and r[0]}
    table_columns: dict[str, set[str]] = {}
    allowed_tables = {spec[0] for spec in COVERAGE_TABLE_SPECS} | {"forward_eps_estimate"}
    for table in sorted(existing_tables & allowed_tables):
        col_rows = db.execute(text(f'PRAGMA table_info("{table}")')).fetchall()
        table_columns[table] = {str(r[1]) for r in col_rows if r and len(r) > 1 and r[1]}
    return existing_tables, table_columns


def _safe_int_or(value: Any, default: int) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _collect_coverage(
    db: Session,
    existing_tables: set[str],
    table_columns: dict[str, set[str]],
    as_of_d: date | None,
) -> dict[str, dict[str, Any]]:
    coverage: dict[str, dict[str, Any]] = {}
    as_of_iso = as_of_d.isoformat() if as_of_d is not None else None
    as_of_ym = as_of_d.strftime("%Y-%m") if as_of_d is not None else None

    for table, stock_col, date_col in COVERAGE_TABLE_SPECS:
        if table not in existing_tables:
            coverage[table] = {
                "rows": 0,
                "distinct_stocks": 0,
                "date_count": 0,
                "first_date": None,
                "last_date": None,
            }
            continue
        cols = table_columns.get(table, set())
        has_stock = stock_col is not None and stock_col in cols
        has_date = date_col is not None and date_col in cols

        # PIT statutory filing-lag filtering for monthly_revenue & quarterly_eps
        if has_date and as_of_d is not None and table in {"monthly_revenue", "quarterly_eps"}:
            sid_expr = f'"{stock_col}"' if has_stock else "NULL"
            if table == "monthly_revenue":
                p1_expr = '"revenue_year"' if "revenue_year" in cols else "NULL"
                p2_expr = '"revenue_month"' if "revenue_month" in cols else "NULL"
            else:
                p1_expr = '"year"' if "year" in cols else "NULL"
                p2_expr = '"quarter"' if "quarter" in cols else "NULL"
            rows = db.execute(
                text(
                    f'SELECT {sid_expr}, "{date_col}", {p1_expr}, {p2_expr} '
                    f'FROM "{table}" WHERE "{date_col}" IS NOT NULL AND "{date_col}" <= :cutoff'
                ),
                {"cutoff": as_of_iso},
            ).fetchall()
            rows_cnt = 0
            stocks_set: set[str] = set()
            dates_set: set[str] = set()
            for r in rows:
                cd = _canonical_date_str(r[1])
                if cd is None:
                    continue
                try:
                    d_obj = date.fromisoformat(cd)
                except (ValueError, OverflowError):
                    continue
                if table == "monthly_revenue":
                    ry = _safe_int_or(r[2], d_obj.year)
                    rm = _safe_int_or(r[3], d_obj.month)
                    if not (1 <= rm <= 12):
                        rm = d_obj.month
                    try:
                        avail = max(d_obj, _revenue_available_after(ry, rm))
                    except (ValueError, OverflowError):
                        try:
                            avail = max(d_obj, _revenue_available_after(d_obj.year, d_obj.month))
                        except (ValueError, OverflowError):
                            continue
                else:
                    yi = _safe_int_or(r[2], d_obj.year)
                    default_q = (d_obj.month - 1) // 3 + 1
                    qi = _safe_int_or(r[3], default_q)
                    if not (1 <= qi <= 4):
                        qi = default_q
                    try:
                        avail = max(d_obj, _quarter_available_after(yi, qi))
                    except (ValueError, OverflowError):
                        try:
                            avail = max(d_obj, _quarter_available_after(d_obj.year, default_q))
                        except (ValueError, OverflowError):
                            continue
                if avail > as_of_d:
                    continue
                rows_cnt += 1
                if has_stock and r[0] is not None:
                    stocks_set.add(str(r[0]))
                dates_set.add(cd)
            coverage[table] = {
                "rows": rows_cnt,
                "distinct_stocks": len(stocks_set),
                "date_count": len(dates_set),
                "first_date": min(dates_set) if dates_set else None,
                "last_date": max(dates_set) if dates_set else None,
            }
            continue

        stock_expr = f'COUNT(DISTINCT "{stock_col}")' if has_stock else "0"
        if has_date:
            date_expr = f'COUNT(DISTINCT "{date_col}"), MIN("{date_col}"), MAX("{date_col}")'
        else:
            date_expr = "0, NULL, NULL"

        where_sql = ""
        params: dict[str, Any] = {}
        if has_date and as_of_d is not None:
            if date_col == "ym":
                # Strict PIT: monthly_pe.ym < as_of_ym (matching valuation_engine.py:1279)
                where_sql = 'WHERE "ym" IS NOT NULL AND "ym" < :cutoff'
                params["cutoff"] = as_of_ym
            elif table == "custodian_shareholders":
                # Strict PIT: TDCC release lag requires date < as_of (strict_pit=True)
                where_sql = f'WHERE "{date_col}" IS NOT NULL AND "{date_col}" < :cutoff'
                params["cutoff"] = as_of_iso
            else:
                where_sql = f'WHERE "{date_col}" IS NOT NULL AND "{date_col}" <= :cutoff'
                params["cutoff"] = as_of_iso

        row = db.execute(
            text(f'SELECT COUNT(*), {stock_expr}, {date_expr} FROM "{table}" {where_sql}'),
            params,
        ).fetchone()
        if not row:
            coverage[table] = {
                "rows": 0,
                "distinct_stocks": 0,
                "date_count": 0,
                "first_date": None,
                "last_date": None,
            }
        else:
            first_raw = str(row[3])[:10] if row[3] is not None else None
            last_raw = str(row[4])[:10] if row[4] is not None else None
            coverage[table] = {
                "rows": int(row[0] or 0),
                "distinct_stocks": int(row[1] or 0),
                "date_count": int(row[2] or 0),
                "first_date": first_raw,
                "last_date": last_raw,
            }
    return coverage


# ---------------------------------------------------------------------------
# Pure NumPy / Pandas Statistical Scorecard Engine
# ---------------------------------------------------------------------------


def wilson_ci95_pct(wins: int, total: int, z: float = 1.96) -> list[float | None]:
    if total <= 0:
        return [None, None]
    p = wins / float(total)
    z2 = z * z
    denom = 1.0 + z2 / float(total)
    centre = p + z2 / (2.0 * float(total))
    spread = z * math.sqrt(max(0.0, (p * (1.0 - p) + z2 / (4.0 * float(total))) / float(total)))
    lo = max(0.0, (centre - spread) / denom) * 100.0
    hi = min(1.0, (centre + spread) / denom) * 100.0
    return [_clean_float(lo, 2), _clean_float(hi, 2)]


def _empty_horizon_metrics(
    strategy_direction: str,
    *,
    include_1d_decomp: bool = False,
) -> dict[str, Any]:
    stress_pass: bool | None = None if strategy_direction in {"avoid", "directional"} else False
    out: dict[str, Any] = {
        "sample_count": 0,
        "win_rate_pct": None,
        "win_rate_ci95": [None, None],
        "avg_gross_return_pct": None,
        "avg_net_return_pct": None,
        "median_net_return_pct": None,
        "p10_net_return_pct": None,
        "worst_net_return_pct": None,
        "benchmark_return_pct": None,
        "excess_return_pct": None,
        "profit_factor": None,
        "payoff_ratio": None,
        "daily_t_stat": None,
        "exit_day_count": 0,
        "sleeve_max_drawdown_pct": None,
        "annualized_sharpe": None,
        "annualized_sortino": None,
        "stress_avg_net_return_pct": None,
        "stress_pass": stress_pass,
    }
    if include_1d_decomp:
        out.update(
            {
                "close_to_close_hit_rate_pct": None,
                "close_to_close_avg_pct": None,
                "overnight_gap_avg_pct": None,
                "open_to_close_gross_avg_pct": None,
            }
        )
    return out


def compute_horizon_metrics(
    net_returns: np.ndarray | Sequence[float],
    gross_returns: np.ndarray | Sequence[float] | None = None,
    exit_dates: Sequence[Any] | np.ndarray | None = None,
    signal_dates: Sequence[Any] | np.ndarray | None = None,
    *,
    trade_directions: Sequence[str] | np.ndarray | None = None,
    strategy_direction: str = "long",
    horizon_days: float = 1.0,
    benchmark_by_date: dict[str, float] | None = None,
    benchmark_values: np.ndarray | Sequence[float] | None = None,
    include_1d_decomp: bool = False,
    close_to_close_pct: np.ndarray | Sequence[float] | None = None,
    overnight_gap_pct: np.ndarray | Sequence[float] | None = None,
    holding_bars: np.ndarray | Sequence[float] | None = None,
) -> dict[str, Any]:
    """Compute exact pure-numpy statistical scorecard for a horizon or managed trade vector."""
    net_arr = np.asarray(net_returns, dtype=np.float64)
    if net_arr.size == 0:
        return _empty_horizon_metrics(strategy_direction, include_1d_decomp=include_1d_decomp)

    valid_mask = np.isfinite(net_arr)
    n_valid = int(valid_mask.sum())
    if n_valid == 0:
        return _empty_horizon_metrics(strategy_direction, include_1d_decomp=include_1d_decomp)

    r = net_arr[valid_mask]
    with np.errstate(over="ignore", invalid="ignore"):
        avg_net = float(r.mean())
        if not math.isfinite(avg_net):
            avg_net = float((r / float(n_valid)).sum())

    if gross_returns is not None:
        g_all = np.asarray(gross_returns, dtype=np.float64)
        g_valid = g_all[valid_mask]
        g_fin = g_valid[np.isfinite(g_valid)]
        if g_fin.size > 0:
            with np.errstate(over="ignore", invalid="ignore"):
                avg_gross: float | None = float(g_fin.mean())
                if not math.isfinite(avg_gross):
                    avg_gross = float((g_fin / float(g_fin.size)).sum())
        else:
            avg_gross = None
    else:
        avg_gross = avg_net

    pos_mask = r > 0.0
    neg_mask = r < 0.0
    wins = int(pos_mask.sum())
    win_rate = wins / float(n_valid) * 100.0
    ci95 = wilson_ci95_pct(wins, n_valid)

    pos_vals = r[pos_mask]
    neg_vals = r[neg_mask]
    with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
        pos_sum = float(pos_vals.sum()) if pos_vals.size > 0 else 0.0
        neg_sum = abs(float(neg_vals.sum())) if neg_vals.size > 0 else 0.0
        if neg_sum > 0.0:
            if not math.isfinite(pos_sum) or not math.isfinite(neg_sum):
                p_scale = float(np.max(np.abs(r)))
                if p_scale > 0.0 and math.isfinite(p_scale):
                    ps_u = float((pos_vals / p_scale).sum()) if pos_vals.size > 0 else 0.0
                    ns_u = abs(float((neg_vals / p_scale).sum())) if neg_vals.size > 0 else 0.0
                    profit_factor: float | None = (ps_u / ns_u) if ns_u > 0.0 else None
                else:
                    profit_factor = None
            else:
                profit_factor = pos_sum / neg_sum
        else:
            profit_factor = None

        if pos_vals.size > 0 and neg_vals.size > 0:
            avg_win = float(pos_vals.mean())
            if not math.isfinite(avg_win):
                avg_win = float((pos_vals / float(pos_vals.size)).sum())
            avg_loss = abs(float(neg_vals.mean()))
            if not math.isfinite(avg_loss):
                avg_loss = abs(float((neg_vals / float(neg_vals.size)).sum()))
            payoff_ratio: float | None = avg_win / avg_loss if avg_loss > 0.0 else None
        else:
            payoff_ratio = None

    # Sleeve divisor: horizon_days for fixed horizons, avg holding_bars for managed exits.
    h_div = max(1.0, float(horizon_days))
    if holding_bars is not None:
        hb_all = np.asarray(holding_bars, dtype=np.float64)[valid_mask]
        hb_fin = hb_all[np.isfinite(hb_all) & (hb_all > 0.0)]
        if hb_fin.size > 0:
            h_div = max(1.0, float(hb_fin.mean()))

    # Exit-date cluster-robust Petersen (2009) t-stat & equal-notional daily sleeve curve.
    exit_day_count = 0
    daily_t_stat: float | None = None
    sleeve_mdd: float | None = None
    ann_sharpe: float | None = None
    ann_sortino: float | None = None

    if exit_dates is not None:
        raw_dates = np.asarray(exit_dates, dtype=object)[valid_mask]
        canon_dates: list[str] = []
        keep_idx: list[int] = []
        for idx_i, raw_d in enumerate(raw_dates):
            if isinstance(raw_d, str) and len(raw_d) == 10 and raw_d[4] == "-" and raw_d[7] == "-":
                canon_dates.append(raw_d)
                keep_idx.append(idx_i)
            else:
                cd = _canonical_date_str(raw_d)
                if cd is not None:
                    canon_dates.append(cd)
                    keep_idx.append(idx_i)
        if keep_idx:
            r_dated = r if len(keep_idx) == n_valid else r[np.asarray(keep_idx, dtype=np.int64)]
            n_dated = float(r_dated.size)
            _, inv = np.unique(np.asarray(canon_dates, dtype="<U10"), return_inverse=True)
            with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
                daily_sums = np.bincount(inv, weights=r_dated)
                exit_day_count = int(daily_sums.size)
                if exit_day_count >= 2:
                    # Use dated mean consistently for cluster centering, scale-normalized to prevent overflow.
                    r_dated_mean = float(r_dated.mean())
                    if not math.isfinite(r_dated_mean):
                        r_dated_mean = float((r_dated / n_dated).sum())
                    r_scale = float(np.max(np.abs(r_dated))) if r_dated.size > 0 else 0.0
                    if math.isfinite(r_scale) and r_scale > 1e100:
                        r_u = r_dated / r_scale
                        r_u_mean = float(r_u.mean())
                        c_u = np.bincount(inv, weights=r_u - r_u_mean)
                        c_max = float(np.max(np.abs(c_u))) if c_u.size > 0 else 0.0
                        if math.isfinite(c_max) and c_max > 0.0:
                            c_n = c_u / c_max
                            se_n = math.sqrt(float(np.sum(c_n * c_n)) * (exit_day_count / float(exit_day_count - 1))) / n_dated
                            if se_n > 0.0 and (r_scale * c_max * se_n) > 1e-12:
                                t_cand = (r_u_mean / c_max) / se_n
                                if math.isfinite(t_cand):
                                    daily_t_stat = t_cand
                    else:
                        cluster_sums = np.bincount(inv, weights=r_dated - r_dated_mean)
                        c_scale = float(np.max(np.abs(cluster_sums))) if cluster_sums.size > 0 else 0.0
                        if math.isfinite(c_scale) and c_scale > 0.0:
                            c_u = cluster_sums / c_scale
                            se_u = math.sqrt(float(np.sum(c_u * c_u)) * (exit_day_count / float(exit_day_count - 1))) / n_dated
                            if se_u > 0.0 and (c_scale * se_u) > 1e-12:
                                t_cand = (r_dated_mean / c_scale) / se_u
                                if math.isfinite(t_cand):
                                    daily_t_stat = t_cand

                k_bar = n_dated / float(exit_day_count)
                with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
                    sleeve_daily = daily_sums / (h_div * k_bar)
                    if not np.all(np.isfinite(sleeve_daily)):
                        sleeve_daily = np.bincount(inv, weights=r_dated / (h_div * k_bar))
                    growth = np.maximum(0.0, 1.0 + sleeve_daily / 100.0)
                    equity = np.cumprod(growth)
                    if np.all(np.isfinite(equity)):
                        peaks = np.maximum(1.0, np.maximum.accumulate(equity))
                        dd = np.where(peaks > 0.0, (equity / peaks - 1.0) * 100.0, np.nan)
                    elif np.any(growth == 0.0):
                        dd = np.array([-100.0], dtype=np.float64)
                    elif np.all(growth > 0.0):
                        log_eq = np.cumsum(np.log(growth))
                        log_pk = np.maximum(0.0, np.maximum.accumulate(log_eq))
                        dd = np.expm1(log_eq - log_pk) * 100.0
                    else:
                        dd = np.full(growth.size, np.nan, dtype=np.float64)
                    fin_dd = dd[np.isfinite(dd)]
                    if fin_dd.size > 0:
                        sleeve_mdd = float(fin_dd.min())

                    if exit_day_count >= 2:
                        s_scale = float(np.max(np.abs(sleeve_daily))) if sleeve_daily.size > 0 else 0.0
                        if math.isfinite(s_scale) and s_scale > 0.0:
                            sd_u = sleeve_daily / s_scale
                            s_mean_u = float(sd_u.mean())
                            s_std_u = float(np.std(sd_u, ddof=1))
                            if math.isfinite(s_std_u) and s_std_u > 0.0 and (s_scale * s_std_u) > 1e-12:
                                sh_cand = math.sqrt(252.0) * s_mean_u / s_std_u
                                if math.isfinite(sh_cand):
                                    ann_sharpe = sh_cand
                            tdd_u = math.sqrt(float(np.mean(np.minimum(0.0, sd_u) ** 2)))
                            if math.isfinite(tdd_u) and tdd_u > 0.0 and (s_scale * tdd_u) > 1e-12:
                                so_cand = math.sqrt(252.0) * s_mean_u / tdd_u
                                if math.isfinite(so_cand):
                                    ann_sortino = so_cand

    # Per-trade side alignment for benchmark alpha and +0.20% cost stress.
    if trade_directions is not None:
        dir_arr = np.asarray(trade_directions, dtype=object)[valid_mask]
        is_long_arr = np.asarray([str(x) != "avoid" for x in dir_arr], dtype=bool)
    else:
        is_long_arr = np.full(n_valid, strategy_direction != "avoid", dtype=bool)

    benchmark_ret: float | None = None
    excess_ret: float | None = None
    if benchmark_values is not None:
        b_all = np.asarray(benchmark_values, dtype=np.float64)[valid_mask]
        b_fin_mask = np.isfinite(b_all)
        if b_fin_mask.any():
            b_fin = b_all[b_fin_mask]
            r_sub = r[b_fin_mask]
            l_sub = is_long_arr[b_fin_mask]
            with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
                alphas = np.where(l_sub, r_sub - b_fin, r_sub + b_fin)
                b_mean = float(b_fin.mean())
                if not math.isfinite(b_mean):
                    b_mean = float((b_fin / float(b_fin.size)).sum())
                benchmark_ret = b_mean if math.isfinite(b_mean) else None
                a_fin = alphas[np.isfinite(alphas)]
                if a_fin.size > 0:
                    a_mean = float(a_fin.mean())
                    if not math.isfinite(a_mean):
                        a_mean = float((a_fin / float(a_fin.size)).sum())
                    excess_ret = a_mean if math.isfinite(a_mean) else None
    elif benchmark_by_date and signal_dates is not None:
        sig_raw = np.asarray(signal_dates, dtype=object)[valid_mask]
        bench_vals_list: list[float] = []
        alpha_vals_list: list[float] = []
        b_get = benchmark_by_date.get
        for idx_i, sd_raw in enumerate(sig_raw):
            if isinstance(sd_raw, str) and len(sd_raw) == 10 and sd_raw[4] == "-" and sd_raw[7] == "-":
                sd_iso: str | None = sd_raw
            else:
                sd_iso = _canonical_date_str(sd_raw)
                if sd_iso is None:
                    continue
            b_val = b_get(sd_iso)
            if b_val is None or not math.isfinite(b_val):
                continue
            bf = float(b_val)
            bench_vals_list.append(bf)
            if is_long_arr[idx_i]:
                a_val = float(r[idx_i]) - bf
            else:
                # Avoid: r_net = -r_stock => alpha = -(r_stock - B) = r_net + B.
                a_val = float(r[idx_i]) + bf
            if math.isfinite(a_val):
                alpha_vals_list.append(a_val)
        with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
            if bench_vals_list:
                bv_arr = np.asarray(bench_vals_list, dtype=np.float64)
                b_mean = float(bv_arr.mean())
                if not math.isfinite(b_mean):
                    b_mean = float((bv_arr / float(bv_arr.size)).sum())
                benchmark_ret = b_mean if math.isfinite(b_mean) else None
            if alpha_vals_list:
                av_arr = np.asarray(alpha_vals_list, dtype=np.float64)
                a_mean = float(av_arr.mean())
                if not math.isfinite(a_mean):
                    a_mean = float((av_arr / float(av_arr.size)).sum())
                excess_ret = a_mean if math.isfinite(a_mean) else None

    # Cost stress (+0.20%): -0.20% on long legs and 0.0% on avoid legs across full vector;
    # pure avoid strategies and 0-long directional sets receive None / None.
    stress_avg: float | None = None
    stress_pass: bool | None = None
    if strategy_direction == "avoid":
        stress_avg = None
        stress_pass = None
    elif not is_long_arr.any():
        stress_avg = None
        stress_pass = None if strategy_direction == "directional" else False
    else:
        stressed = np.where(is_long_arr, r - ADDITIONAL_STRESS_COST_PCT, r)
        with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
            s_avg = float(stressed.mean())
            if not math.isfinite(s_avg):
                s_avg = float((stressed / float(stressed.size)).sum())
            s_pos = float(stressed[stressed > 0.0].sum())
            s_neg = abs(float(stressed[stressed < 0.0].sum()))
            stress_avg = s_avg
            if s_neg > 0.0:
                if not math.isfinite(s_pos) or not math.isfinite(s_neg):
                    st_sc = float(np.max(np.abs(stressed)))
                    if st_sc > 0.0 and math.isfinite(st_sc):
                        s_pf = float((stressed[stressed > 0.0] / st_sc).sum()) / abs(float((stressed[stressed < 0.0] / st_sc).sum()))
                    else:
                        s_pf = 0.0
                else:
                    s_pf = s_pos / s_neg
                stress_pass = bool(math.isfinite(s_avg) and s_avg > 1e-12 and math.isfinite(s_pf) and s_pf > 1.0 + 1e-12)
            else:
                stress_pass = bool(math.isfinite(s_avg) and s_avg > 1e-12 and s_pos > 1e-12)

    with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
        r_max_abs = float(np.max(np.abs(r))) if r.size > 0 else 0.0
        if r_max_abs > 1e150 and math.isfinite(r_max_abs):
            med_r = float(np.median(r / r_max_abs)) * r_max_abs
            p10_r = float(np.quantile(r / r_max_abs, 0.10)) * r_max_abs
        else:
            med_r = float(np.median(r))
            p10_r = float(np.quantile(r, 0.10))

    out: dict[str, Any] = {
        "sample_count": n_valid,
        "win_rate_pct": _clean_float(win_rate, 2),
        "win_rate_ci95": ci95,
        "avg_gross_return_pct": _clean_float(avg_gross, 3),
        "avg_net_return_pct": _clean_float(avg_net, 3),
        "median_net_return_pct": _clean_float(med_r, 3),
        "p10_net_return_pct": _clean_float(p10_r, 3),
        "worst_net_return_pct": _clean_float(float(r.min()), 3),
        "benchmark_return_pct": _clean_float(benchmark_ret, 3),
        "excess_return_pct": _clean_float(excess_ret, 3),
        "profit_factor": _clean_float(profit_factor, 3),
        "payoff_ratio": _clean_float(payoff_ratio, 3),
        "daily_t_stat": _clean_float(daily_t_stat, 3),
        "exit_day_count": exit_day_count,
        "sleeve_max_drawdown_pct": _clean_float(sleeve_mdd, 3),
        "annualized_sharpe": _clean_float(ann_sharpe, 3),
        "annualized_sortino": _clean_float(ann_sortino, 3),
        "stress_avg_net_return_pct": _clean_float(stress_avg, 3),
        "stress_pass": stress_pass,
    }

    if include_1d_decomp:
        ctc_hit: float | None = None
        ctc_avg: float | None = None
        gap_avg: float | None = None
        with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
            if close_to_close_pct is not None:
                ctc_arr = np.asarray(close_to_close_pct, dtype=np.float64)[valid_mask]
                ctc_fin = ctc_arr[np.isfinite(ctc_arr)]
                if ctc_fin.size > 0:
                    ctc_hit = float((ctc_fin > 0.0).sum()) / float(ctc_fin.size) * 100.0
                    c_mean = float(ctc_fin.mean())
                    if not math.isfinite(c_mean):
                        c_mean = float((ctc_fin / float(ctc_fin.size)).sum())
                    ctc_avg = c_mean if math.isfinite(c_mean) else None
            if overnight_gap_pct is not None:
                gap_arr = np.asarray(overnight_gap_pct, dtype=np.float64)[valid_mask]
                gap_fin = gap_arr[np.isfinite(gap_arr)]
                if gap_fin.size > 0:
                    g_mean = float(gap_fin.mean())
                    if not math.isfinite(g_mean):
                        g_mean = float((gap_fin / float(gap_fin.size)).sum())
                    gap_avg = g_mean if math.isfinite(g_mean) else None
        out["close_to_close_hit_rate_pct"] = _clean_float(ctc_hit, 2)
        out["close_to_close_avg_pct"] = _clean_float(ctc_avg, 3)
        out["overnight_gap_avg_pct"] = _clean_float(gap_avg, 3)
        out["open_to_close_gross_avg_pct"] = out["avg_gross_return_pct"]

    return out


def _compute_horizon_metrics_from_codes(
    net_returns: np.ndarray,
    gross_returns: np.ndarray,
    exit_date_codes: np.ndarray,
    signal_date_codes: np.ndarray,
    is_long_arr: np.ndarray,
    *,
    strategy_direction: str,
    horizon_days: float,
    bench_by_code: np.ndarray | None = None,
    include_1d_decomp: bool = False,
    close_to_close_pct: np.ndarray | None = None,
    overnight_gap_pct: np.ndarray | None = None,
) -> dict[str, Any]:
    """Columnar O(N) fast path for large arrays (e.g. 4.5M-row market_view) using integer date codes."""
    valid = np.isfinite(net_returns)
    n_valid = int(valid.sum())
    if n_valid == 0:
        return _empty_horizon_metrics(strategy_direction, include_1d_decomp=include_1d_decomp)

    r = net_returns[valid]
    g_sub = gross_returns[valid]
    g_fin = g_sub[np.isfinite(g_sub)]
    with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
        avg_net = float(r.mean())
        if not math.isfinite(avg_net):
            avg_net = float((r / float(n_valid)).sum())
        if g_fin.size > 0:
            avg_gross: float | None = float(g_fin.mean())
            if not math.isfinite(avg_gross):
                avg_gross = float((g_fin / float(g_fin.size)).sum())
        else:
            avg_gross = None

        pos_mask = r > 0.0
        neg_mask = r < 0.0
        wins = int(pos_mask.sum())
        win_rate = wins / float(n_valid) * 100.0
        ci95 = wilson_ci95_pct(wins, n_valid)

        pos_vals = r[pos_mask]
        neg_vals = r[neg_mask]
        pos_sum = float(pos_vals.sum()) if pos_vals.size > 0 else 0.0
        neg_sum = abs(float(neg_vals.sum())) if neg_vals.size > 0 else 0.0
        if neg_sum > 0.0:
            if not math.isfinite(pos_sum) or not math.isfinite(neg_sum):
                p_scale = float(np.max(np.abs(r)))
                if p_scale > 0.0 and math.isfinite(p_scale):
                    ps_u = float((pos_vals / p_scale).sum()) if pos_vals.size > 0 else 0.0
                    ns_u = abs(float((neg_vals / p_scale).sum())) if neg_vals.size > 0 else 0.0
                    profit_factor: float | None = (ps_u / ns_u) if ns_u > 0.0 else None
                else:
                    profit_factor = None
            else:
                profit_factor = pos_sum / neg_sum
        else:
            profit_factor = None
        if pos_vals.size > 0 and neg_vals.size > 0:
            avg_win = float(pos_vals.mean())
            if not math.isfinite(avg_win):
                avg_win = float((pos_vals / float(pos_vals.size)).sum())
            avg_loss = abs(float(neg_vals.mean()))
            if not math.isfinite(avg_loss):
                avg_loss = abs(float((neg_vals / float(neg_vals.size)).sum()))
            payoff_ratio: float | None = avg_win / avg_loss if avg_loss > 0.0 else None
        else:
            payoff_ratio = None

    h_div = max(1.0, float(horizon_days))
    codes = exit_date_codes[valid]
    dated = codes >= 0
    exit_day_count = 0
    daily_t_stat: float | None = None
    sleeve_mdd: float | None = None
    ann_sharpe: float | None = None
    ann_sortino: float | None = None

    if dated.any():
        c_valid = codes[dated]
        r_dated = r[dated]
        n_dated = float(r_dated.size)
        max_c = int(c_valid.max())
        with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
            if max_c < 50_000:
                raw_counts = np.bincount(c_valid, minlength=max_c + 1)
                nz = raw_counts > 0
                daily_sums = np.bincount(c_valid, weights=r_dated, minlength=max_c + 1)[nz]
                exit_day_count = int(daily_sums.size)
                if exit_day_count >= 2:
                    r_mean = float(r_dated.mean())
                    if not math.isfinite(r_mean):
                        r_mean = float((r_dated / n_dated).sum())
                    r_scale = float(np.max(np.abs(r_dated))) if r_dated.size > 0 else 0.0
                    if math.isfinite(r_scale) and r_scale > 1e100:
                        r_u = r_dated / r_scale
                        r_u_mean = float(r_u.mean())
                        c_u = np.bincount(c_valid, weights=r_u - r_u_mean, minlength=max_c + 1)[nz]
                        c_max = float(np.max(np.abs(c_u))) if c_u.size > 0 else 0.0
                        if math.isfinite(c_max) and c_max > 0.0:
                            c_n = c_u / c_max
                            se_n = math.sqrt(float(np.sum(c_n * c_n)) * (exit_day_count / float(exit_day_count - 1))) / n_dated
                            if se_n > 0.0 and (r_scale * c_max * se_n) > 1e-12:
                                t_cand = (r_u_mean / c_max) / se_n
                                if math.isfinite(t_cand):
                                    daily_t_stat = t_cand
                    else:
                        cluster_sums = np.bincount(c_valid, weights=r_dated - r_mean, minlength=max_c + 1)[nz]
                        c_scale = float(np.max(np.abs(cluster_sums))) if cluster_sums.size > 0 else 0.0
                        if math.isfinite(c_scale) and c_scale > 0.0:
                            c_u = cluster_sums / c_scale
                            se_u = math.sqrt(float(np.sum(c_u * c_u)) * (exit_day_count / float(exit_day_count - 1))) / n_dated
                            if se_u > 0.0 and (c_scale * se_u) > 1e-12:
                                t_cand = (r_mean / c_scale) / se_u
                                if math.isfinite(t_cand):
                                    daily_t_stat = t_cand
            else:
                _, inv = np.unique(c_valid, return_inverse=True)
                daily_sums = np.bincount(inv, weights=r_dated)
                exit_day_count = int(daily_sums.size)
                if exit_day_count >= 2:
                    r_mean = float(r_dated.mean())
                    if not math.isfinite(r_mean):
                        r_mean = float((r_dated / n_dated).sum())
                    r_scale = float(np.max(np.abs(r_dated))) if r_dated.size > 0 else 0.0
                    if math.isfinite(r_scale) and r_scale > 1e100:
                        r_u = r_dated / r_scale
                        r_u_mean = float(r_u.mean())
                        c_u = np.bincount(inv, weights=r_u - r_u_mean)
                        c_max = float(np.max(np.abs(c_u))) if c_u.size > 0 else 0.0
                        if math.isfinite(c_max) and c_max > 0.0:
                            c_n = c_u / c_max
                            se_n = math.sqrt(float(np.sum(c_n * c_n)) * (exit_day_count / float(exit_day_count - 1))) / n_dated
                            if se_n > 0.0 and (r_scale * c_max * se_n) > 1e-12:
                                t_cand = (r_u_mean / c_max) / se_n
                                if math.isfinite(t_cand):
                                    daily_t_stat = t_cand
                    else:
                        cluster_sums = np.bincount(inv, weights=r_dated - r_mean)
                        c_scale = float(np.max(np.abs(cluster_sums))) if cluster_sums.size > 0 else 0.0
                        if math.isfinite(c_scale) and c_scale > 0.0:
                            c_u = cluster_sums / c_scale
                            se_u = math.sqrt(float(np.sum(c_u * c_u)) * (exit_day_count / float(exit_day_count - 1))) / n_dated
                            if se_u > 0.0 and (c_scale * se_u) > 1e-12:
                                t_cand = (r_mean / c_scale) / se_u
                                if math.isfinite(t_cand):
                                    daily_t_stat = t_cand

            with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
                k_bar = n_dated / float(exit_day_count)
                sleeve_daily = daily_sums / (h_div * k_bar)
                if not np.all(np.isfinite(sleeve_daily)):
                    if max_c < 50_000:
                        sleeve_daily = np.bincount(c_valid, weights=r_dated / (h_div * k_bar), minlength=max_c + 1)[nz]
                    else:
                        sleeve_daily = np.bincount(inv, weights=r_dated / (h_div * k_bar))
                growth = np.maximum(0.0, 1.0 + sleeve_daily / 100.0)
                equity = np.cumprod(growth)
                if np.all(np.isfinite(equity)):
                    peaks = np.maximum(1.0, np.maximum.accumulate(equity))
                    dd = np.where(peaks > 0.0, (equity / peaks - 1.0) * 100.0, np.nan)
                elif np.any(growth == 0.0):
                    dd = np.array([-100.0], dtype=np.float64)
                elif np.all(growth > 0.0):
                    log_eq = np.cumsum(np.log(growth))
                    log_pk = np.maximum(0.0, np.maximum.accumulate(log_eq))
                    dd = np.expm1(log_eq - log_pk) * 100.0
                else:
                    dd = np.full(growth.size, np.nan, dtype=np.float64)
                fin_dd = dd[np.isfinite(dd)]
                if fin_dd.size > 0:
                    sleeve_mdd = float(fin_dd.min())
            if exit_day_count >= 2:
                s_scale = float(np.max(np.abs(sleeve_daily))) if sleeve_daily.size > 0 else 0.0
                if math.isfinite(s_scale) and s_scale > 0.0:
                    sd_u = sleeve_daily / s_scale
                    s_mean_u = float(sd_u.mean())
                    s_std_u = float(np.std(sd_u, ddof=1))
                    if math.isfinite(s_std_u) and s_std_u > 0.0 and (s_scale * s_std_u) > 1e-12:
                        sh_cand = math.sqrt(252.0) * s_mean_u / s_std_u
                        if math.isfinite(sh_cand):
                            ann_sharpe = sh_cand
                    tdd_u = math.sqrt(float(np.mean(np.minimum(0.0, sd_u) ** 2)))
                    if math.isfinite(tdd_u) and tdd_u > 0.0 and (s_scale * tdd_u) > 1e-12:
                        so_cand = math.sqrt(252.0) * s_mean_u / tdd_u
                        if math.isfinite(so_cand):
                            ann_sortino = so_cand

    long_sub = is_long_arr[valid]
    benchmark_ret: float | None = None
    excess_ret: float | None = None
    if bench_by_code is not None and bench_by_code.size > 0:
        s_codes = signal_date_codes[valid]
        in_range = (s_codes >= 0) & (s_codes < bench_by_code.size)
        if in_range.any():
            b_vals = bench_by_code[s_codes[in_range]]
            b_fin_mask = np.isfinite(b_vals)
            if b_fin_mask.any():
                b_fin = b_vals[b_fin_mask]
                r_sub = r[in_range][b_fin_mask]
                l_sub = long_sub[in_range][b_fin_mask]
                with np.errstate(over="ignore", invalid="ignore"):
                    alphas = np.where(l_sub, r_sub - b_fin, r_sub + b_fin)
                    benchmark_ret = float(b_fin.mean())
                    if not math.isfinite(benchmark_ret):
                        benchmark_ret = float((b_fin / float(b_fin.size)).sum())
                    excess_ret = float(alphas.mean())
                    if not math.isfinite(excess_ret):
                        excess_ret = float((alphas / float(alphas.size)).sum())

    stress_avg: float | None = None
    stress_pass: bool | None = None
    if strategy_direction != "avoid":
        if not long_sub.any():
            stress_avg = None
            stress_pass = None if strategy_direction == "directional" else False
        else:
            stressed = np.where(long_sub, r - ADDITIONAL_STRESS_COST_PCT, r)
            with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
                s_avg = float(stressed.mean())
                if not math.isfinite(s_avg):
                    s_avg = float((stressed / float(stressed.size)).sum())
                s_pos = float(stressed[stressed > 0.0].sum())
                s_neg = abs(float(stressed[stressed < 0.0].sum()))
                stress_avg = s_avg
                if s_neg > 0.0:
                    if not math.isfinite(s_pos) or not math.isfinite(s_neg):
                        st_sc = float(np.max(np.abs(stressed)))
                        if st_sc > 0.0 and math.isfinite(st_sc):
                            s_pf = float((stressed[stressed > 0.0] / st_sc).sum()) / abs(float((stressed[stressed < 0.0] / st_sc).sum()))
                        else:
                            s_pf = 0.0
                    else:
                        s_pf = s_pos / s_neg
                    stress_pass = bool(math.isfinite(s_avg) and s_avg > 1e-12 and math.isfinite(s_pf) and s_pf > 1.0 + 1e-12)
                else:
                    stress_pass = bool(math.isfinite(s_avg) and s_avg > 1e-12 and s_pos > 1e-12)

    with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
        r_max_abs = float(np.max(np.abs(r))) if r.size > 0 else 0.0
        if r_max_abs > 1e150 and math.isfinite(r_max_abs):
            med_r = float(np.median(r / r_max_abs)) * r_max_abs
            p10_r = float(np.quantile(r / r_max_abs, 0.10)) * r_max_abs
        else:
            med_r = float(np.median(r))
            p10_r = float(np.quantile(r, 0.10))

    out: dict[str, Any] = {
        "sample_count": n_valid,
        "win_rate_pct": _clean_float(win_rate, 2),
        "win_rate_ci95": ci95,
        "avg_gross_return_pct": _clean_float(avg_gross, 3),
        "avg_net_return_pct": _clean_float(avg_net, 3),
        "median_net_return_pct": _clean_float(med_r, 3),
        "p10_net_return_pct": _clean_float(p10_r, 3),
        "worst_net_return_pct": _clean_float(float(r.min()), 3),
        "benchmark_return_pct": _clean_float(benchmark_ret, 3),
        "excess_return_pct": _clean_float(excess_ret, 3),
        "profit_factor": _clean_float(profit_factor, 3),
        "payoff_ratio": _clean_float(payoff_ratio, 3),
        "daily_t_stat": _clean_float(daily_t_stat, 3),
        "exit_day_count": exit_day_count,
        "sleeve_max_drawdown_pct": _clean_float(sleeve_mdd, 3),
        "annualized_sharpe": _clean_float(ann_sharpe, 3),
        "annualized_sortino": _clean_float(ann_sortino, 3),
        "stress_avg_net_return_pct": _clean_float(stress_avg, 3),
        "stress_pass": stress_pass,
    }
    if include_1d_decomp:
        ctc_hit: float | None = None
        ctc_avg: float | None = None
        gap_avg: float | None = None
        with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
            if close_to_close_pct is not None:
                ctc_fin = close_to_close_pct[valid]
                ctc_fin = ctc_fin[np.isfinite(ctc_fin)]
                if ctc_fin.size > 0:
                    ctc_hit = float((ctc_fin > 0.0).sum()) / float(ctc_fin.size) * 100.0
                    c_mean = float(ctc_fin.mean())
                    if not math.isfinite(c_mean):
                        c_mean = float((ctc_fin / float(ctc_fin.size)).sum())
                    ctc_avg = c_mean if math.isfinite(c_mean) else None
            if overnight_gap_pct is not None:
                gap_fin = overnight_gap_pct[valid]
                gap_fin = gap_fin[np.isfinite(gap_fin)]
                if gap_fin.size > 0:
                    g_mean = float(gap_fin.mean())
                    if not math.isfinite(g_mean):
                        g_mean = float((gap_fin / float(gap_fin.size)).sum())
                    gap_avg = g_mean if math.isfinite(g_mean) else None
        out["close_to_close_hit_rate_pct"] = _clean_float(ctc_hit, 2)
        out["close_to_close_avg_pct"] = _clean_float(ctc_avg, 3)
        out["overnight_gap_avg_pct"] = _clean_float(gap_avg, 3)
        out["open_to_close_gross_avg_pct"] = out["avg_gross_return_pct"]
    return out


def _rankdata_from_sorted(sa: np.ndarray, order: np.ndarray) -> np.ndarray:
    """Pure-NumPy 1-based average-tie ranks matching pandas.Series.rank(method='average')."""
    n = sa.size
    if n == 0:
        return np.empty(0, dtype=np.float64)
    out = np.empty(n, dtype=np.float64)
    if n == 1:
        out[0] = 1.0
        return out
    eq_adj = sa[1:] == sa[:-1]
    if not eq_adj.any():
        out[order] = np.arange(1.0, n + 1.0, dtype=np.float64)
        return out
    diff = np.empty(n + 1, dtype=bool)
    diff[0] = True
    diff[n] = True
    diff[1:n] = ~eq_adj
    bounds = np.flatnonzero(diff)
    starts = bounds[:-1]
    ends = bounds[1:]
    avg_ranks = 0.5 * (starts + ends + 1.0)
    out[order] = np.repeat(avg_ranks, ends - starts)
    return out


def _daily_ic_and_quintiles(
    x: np.ndarray,
    y: np.ndarray,
    min_cross_section: int,
) -> tuple[float | None, float | None, tuple[float, float, float] | None]:
    m = int(x.size)
    if m < min_cross_section:
        return None, None, None

    mf = float(m)
    pearson_val: float | None = None
    with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
        ax_max = float(np.max(np.abs(x)))
        ay_max = float(np.max(np.abs(y)))
        x_scale = ax_max if (math.isfinite(ax_max) and ax_max > 1e100) else 1.0
        y_scale = ay_max if (math.isfinite(ay_max) and ay_max > 1e100) else 1.0
        xs = x / x_scale if x_scale != 1.0 else x
        ys = y / y_scale if y_scale != 1.0 else y

        mean_x = float(xs.sum()) / mf
        if not math.isfinite(mean_x):
            mean_x = float((xs / mf).sum())
        mean_y = float(ys.sum()) / mf
        if not math.isfinite(mean_y):
            mean_y = float((ys / mf).sum())
        dx = xs - mean_x
        dy = ys - mean_y
        mx = float(np.max(np.abs(dx)))
        my = float(np.max(np.abs(dy)))
        if math.isfinite(mx) and math.isfinite(my) and mx > 0.0 and my > 0.0:
            dx_u = dx / mx
            dy_u = dy / my
            sx_var_u = float(np.dot(dx_u, dx_u))
            sy_var_u = float(np.dot(dy_u, dy_u))
            std_x_s = mx * math.sqrt(sx_var_u / mf)
            std_y_s = my * math.sqrt(sy_var_u / mf)
            has_x_std = (x_scale > 1.0 and std_x_s > 0.0) or (std_x_s * x_scale > 1e-12)
            has_y_std = (y_scale > 1.0 and std_y_s > 0.0) or (std_y_s * y_scale > 1e-12)
            denom_u = math.sqrt(sx_var_u * sy_var_u)
            if math.isfinite(denom_u) and denom_u > 1e-15 and has_x_std and has_y_std:
                p_raw = float(np.dot(dx_u, dy_u)) / denom_u
                if math.isfinite(p_raw):
                    pearson_val = -1.0 if p_raw < -1.0 else (1.0 if p_raw > 1.0 else p_raw)

        xs_span = float(xs.max() - xs.min())
        ys_span = float(ys.max() - ys.min())
        x_spread = (x_scale > 1.0 and xs_span > 0.0) or (xs_span * x_scale > 1e-12)
        y_spread = (y_scale > 1.0 and ys_span > 0.0) or (ys_span * y_scale > 1e-12)

    spearman_val: float | None = None
    quintile_tuple: tuple[float, float, float] | None = None

    if x_spread:
        order_x = x.argsort(kind="mergesort")
        sx = x[order_x]
        sy = y[order_x]

        if y_spread:
            rx = _rankdata_from_sorted(sx, order_x)
            order_y = y.argsort(kind="mergesort")
            ry = _rankdata_from_sorted(y[order_y], order_y)
            # Average-tie 1-based ranks always have exact mean (m + 1) / 2.
            rank_mean = 0.5 * (mf + 1.0)
            drx = rx - rank_mean
            dry = ry - rank_mean
            srx = float(np.dot(drx, drx))
            sry = float(np.dot(dry, dry))
            rdenom = math.sqrt(srx * sry)
            if rdenom > 1e-15:
                s_raw = float(np.dot(drx, dry)) / rdenom
                spearman_val = -1.0 if s_raw < -1.0 else (1.0 if s_raw > 1.0 else s_raw)

        # O(1) sorted-slice permutation-invariant tie-safe top/bottom quintiles
        q_size = max(1, m // 5)
        qf = float(q_size)
        with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
            if q_size < m and sx[q_size - 1] == sx[q_size]:
                v_lo = sx[q_size - 1]
                lo_start = int(sx.searchsorted(v_lo, side="left"))
                lo_end = int(sx.searchsorted(v_lo, side="right"))
                bot_sum = float(sy[:lo_start].sum()) if lo_start > 0 else 0.0
                tie_mean = float(sy[lo_start:lo_end].mean())
                if not math.isfinite(tie_mean):
                    tie_mean = float((sy[lo_start:lo_end] / float(lo_end - lo_start)).sum())
                bot_q = (bot_sum / qf) + tie_mean * (float(q_size - lo_start) / qf)
                if not math.isfinite(bot_q):
                    bot_part = float((sy[:lo_start] / qf).sum()) if lo_start > 0 else 0.0
                    bot_q = bot_part + tie_mean * (float(q_size - lo_start) / qf)
            else:
                bot_q = float(sy[:q_size].sum()) / qf
                if not math.isfinite(bot_q):
                    bot_q = float((sy[:q_size] / qf).sum())

            top_idx = m - q_size
            if top_idx > 0 and sx[top_idx - 1] == sx[top_idx]:
                v_hi = sx[top_idx]
                hi_start = int(sx.searchsorted(v_hi, side="left"))
                hi_end = int(sx.searchsorted(v_hi, side="right"))
                top_sum = float(sy[hi_end:].sum()) if hi_end < m else 0.0
                tie_mean = float(sy[hi_start:hi_end].mean())
                if not math.isfinite(tie_mean):
                    tie_mean = float((sy[hi_start:hi_end] / float(hi_end - hi_start)).sum())
                top_q = (top_sum / qf) + tie_mean * (float(hi_end - top_idx) / qf)
                if not math.isfinite(top_q):
                    top_part = float((sy[hi_end:] / qf).sum()) if hi_end < m else 0.0
                    top_q = top_part + tie_mean * (float(hi_end - top_idx) / qf)
            else:
                top_q = float(sy[top_idx:].sum()) / qf
                if not math.isfinite(top_q):
                    top_q = float((sy[top_idx:] / qf).sum())
            spread_q = top_q - bot_q
        if math.isfinite(top_q) and math.isfinite(bot_q) and math.isfinite(spread_q):
            quintile_tuple = (top_q, bot_q, spread_q)

    return pearson_val, spearman_val, quintile_tuple


def _finalize_cross_sectional(
    by_horizon: dict[str, dict[str, Any]],
    horizons: Sequence[int],
    score_orientation: str,
) -> dict[str, Any]:
    primary_key: str | None = None
    if "5d" in by_horizon and int(by_horizon["5d"].get("ic_day_count") or 0) > 0:
        primary_key = "5d"
    else:
        for h in horizons:
            hk = f"{h}d"
            if hk in by_horizon and int(by_horizon[hk].get("ic_day_count") or 0) > 0:
                primary_key = hk
                break
    if primary_key is None:
        primary_key = "5d" if "5d" in by_horizon else (f"{horizons[0]}d" if horizons else "5d")
    prim = by_horizon.get(primary_key, {})
    return {
        "primary_horizon": primary_key,
        "score_orientation": score_orientation,
        "pearson_ic": prim.get("pearson_ic"),
        "spearman_rank_ic": prim.get("spearman_rank_ic"),
        "ic_ir": prim.get("ic_ir"),
        "top_quintile_return_pct": prim.get("top_quintile_return_pct"),
        "bottom_quintile_return_pct": prim.get("bottom_quintile_return_pct"),
        "top_bottom_spread_pct": prim.get("top_bottom_spread_pct"),
        "by_horizon": by_horizon,
    }


def _aggregate_ic_lists(
    pearson_ics: list[float],
    spearman_ics: list[float],
    top_qs: list[float],
    bot_qs: list[float],
    spreads: list[float],
) -> dict[str, Any]:
    def _safe_mean(vals: list[float]) -> float | None:
        if not vals:
            return None
        arr = np.asarray(vals, dtype=np.float64)
        arr = arr[np.isfinite(arr)]
        if arr.size == 0:
            return None
        with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
            m = float(arr.mean())
            if not math.isfinite(m):
                m = float((arr / float(arr.size)).sum())
            return m if math.isfinite(m) else None

    ic_ir: float | None = None
    if len(spearman_ics) >= 2:
        sp_arr = np.asarray(spearman_ics, dtype=np.float64)
        sp_arr = sp_arr[np.isfinite(sp_arr)]
        if sp_arr.size >= 2:
            with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
                sp_scale = float(np.max(np.abs(sp_arr)))
                if math.isfinite(sp_scale) and sp_scale > 0.0:
                    sp_u = sp_arr / sp_scale
                    sd_u = float(np.std(sp_u, ddof=1))
                    if math.isfinite(sd_u) and sd_u > 0.0 and (sp_scale * sd_u) > 1e-12:
                        ir_cand = float(sp_u.mean()) / sd_u
                        if math.isfinite(ir_cand):
                            ic_ir = ir_cand
    return {
        "ic_day_count": len(spearman_ics),
        "quintile_day_count": len(spreads),
        "pearson_ic": _clean_float(_safe_mean(pearson_ics), 4),
        "spearman_rank_ic": _clean_float(_safe_mean(spearman_ics), 4),
        "ic_ir": _clean_float(ic_ir, 4),
        "top_quintile_return_pct": _clean_float(_safe_mean(top_qs), 3),
        "bottom_quintile_return_pct": _clean_float(_safe_mean(bot_qs), 3),
        "top_bottom_spread_pct": _clean_float(_safe_mean(spreads), 3),
    }


def compute_cross_sectional_metrics(
    panel: pd.DataFrame,
    *,
    score_col: str = "score",
    horizons: Sequence[int] = DEFAULT_HORIZONS,
    min_cross_section: int = 5,
    score_orientation: str = "bullish_higher_is_better",
) -> dict[str, Any]:
    """Compute pure numpy/pandas Pearson IC, tie-aware Spearman RankIC, IC-IR, and tie-safe quintiles."""
    by_horizon: dict[str, dict[str, Any]] = {}
    if panel.empty or "signal_date" not in panel.columns or score_col not in panel.columns:
        for h in horizons:
            by_horizon[f"{h}d"] = _aggregate_ic_lists([], [], [], [], [])
        return _finalize_cross_sectional(by_horizon, horizons, score_orientation)

    df = panel.copy()
    df["_sig_date"] = [_canonical_date_str(v) for v in df["signal_date"]]
    df = df.dropna(subset=["_sig_date"]).sort_values("_sig_date", kind="mergesort")
    if df.empty:
        for h in horizons:
            by_horizon[f"{h}d"] = _aggregate_ic_lists([], [], [], [], [])
        return _finalize_cross_sectional(by_horizon, horizons, score_orientation)

    scores_all = pd.to_numeric(df[score_col], errors="coerce").to_numpy(dtype=np.float64)
    dates_arr = df["_sig_date"].to_numpy()
    _, date_starts = np.unique(dates_arr, return_index=True)
    date_starts = np.sort(date_starts)
    date_ends = np.append(date_starts[1:], len(df))

    for h in horizons:
        col = f"raw_return_{h}d_pct"
        if col not in df.columns:
            by_horizon[f"{h}d"] = _aggregate_ic_lists([], [], [], [], [])
            continue
        rets_all = pd.to_numeric(df[col], errors="coerce").to_numpy(dtype=np.float64)
        pearson_ics: list[float] = []
        spearman_ics: list[float] = []
        top_qs: list[float] = []
        bot_qs: list[float] = []
        spreads: list[float] = []
        for ds, de in zip(date_starts, date_ends):
            xs = scores_all[ds:de]
            ys = rets_all[ds:de]
            fin = np.isfinite(xs) & np.isfinite(ys)
            if int(fin.sum()) < min_cross_section:
                continue
            p_ic, s_ic, q_res = _daily_ic_and_quintiles(xs[fin], ys[fin], min_cross_section)
            if p_ic is not None:
                pearson_ics.append(p_ic)
            if s_ic is not None:
                spearman_ics.append(s_ic)
            if q_res is not None:
                top_qs.append(q_res[0])
                bot_qs.append(q_res[1])
                spreads.append(q_res[2])
        by_horizon[f"{h}d"] = _aggregate_ic_lists(pearson_ics, spearman_ics, top_qs, bot_qs, spreads)

    return _finalize_cross_sectional(by_horizon, horizons, score_orientation)


def _compute_cross_sectional_from_arrays(
    date_codes: np.ndarray,
    scores: np.ndarray,
    raw_returns_by_h: dict[int, np.ndarray],
    horizons: Sequence[int],
    *,
    min_cross_section: int = 5,
    score_orientation: str = "bullish_higher_is_better",
) -> dict[str, Any]:
    """Columnar O(N log N) cross-sectional IC / RankIC / quintiles for large arrays."""
    by_horizon: dict[str, dict[str, Any]] = {}
    if date_codes.size == 0:
        for h in horizons:
            by_horizon[f"{h}d"] = _aggregate_ic_lists([], [], [], [], [])
        return _finalize_cross_sectional(by_horizon, horizons, score_orientation)

    order = np.argsort(date_codes, kind="mergesort")
    sorted_dates = date_codes[order]
    sorted_scores = scores[order]
    changed = np.empty(sorted_dates.size, dtype=bool)
    changed[0] = True
    if sorted_dates.size > 1:
        changed[1:] = sorted_dates[1:] != sorted_dates[:-1]
    starts = np.flatnonzero(changed)
    ends = np.append(starts[1:], sorted_dates.size)

    for h in horizons:
        rets_raw = raw_returns_by_h.get(h)
        if rets_raw is None:
            by_horizon[f"{h}d"] = _aggregate_ic_lists([], [], [], [], [])
            continue
        sorted_rets = rets_raw[order]
        pearson_ics: list[float] = []
        spearman_ics: list[float] = []
        top_qs: list[float] = []
        bot_qs: list[float] = []
        spreads: list[float] = []
        for ds, de in zip(starts, ends):
            xs = sorted_scores[ds:de]
            ys = sorted_rets[ds:de]
            fin = np.isfinite(xs) & np.isfinite(ys)
            if int(fin.sum()) < min_cross_section:
                continue
            p_ic, s_ic, q_res = _daily_ic_and_quintiles(xs[fin], ys[fin], min_cross_section)
            if p_ic is not None:
                pearson_ics.append(p_ic)
            if s_ic is not None:
                spearman_ics.append(s_ic)
            if q_res is not None:
                top_qs.append(q_res[0])
                bot_qs.append(q_res[1])
                spreads.append(q_res[2])
        by_horizon[f"{h}d"] = _aggregate_ic_lists(pearson_ics, spearman_ics, top_qs, bot_qs, spreads)

    return _finalize_cross_sectional(by_horizon, horizons, score_orientation)


def compute_portfolio_diagnostics(
    signal_dates: Sequence[Any],
    stock_ids: Sequence[Any],
) -> dict[str, Any]:
    """Compute avg_daily_picks, max_daily_picks, turnover_pct, distinct_stocks on active dates."""
    picks_by_date: dict[str, set[str]] = {}
    all_stocks: set[str] = set()
    for raw_d, raw_sid in zip(signal_dates, stock_ids):
        d_iso = _canonical_date_str(raw_d)
        sid = str(raw_sid or "").strip()
        if d_iso is None or not sid:
            continue
        picks_by_date.setdefault(d_iso, set()).add(sid)
        all_stocks.add(sid)

    if not picks_by_date:
        return {
            "avg_daily_picks": 0.0,
            "max_daily_picks": 0,
            "turnover_pct": None,
            "distinct_stocks": 0,
        }

    ordered_dates = sorted(picks_by_date)
    sets = [picks_by_date[d] for d in ordered_dates]
    sizes = [len(s) for s in sets]
    avg_picks = sum(sizes) / float(len(sizes))
    max_picks = max(sizes)
    turnover: float | None = None
    if len(sets) >= 2:
        turns: list[float] = []
        for idx in range(1, len(sets)):
            prev_s = sets[idx - 1]
            cur_s = sets[idx]
            denom = max(len(prev_s), len(cur_s))
            if denom > 0:
                turns.append((1.0 - len(prev_s & cur_s) / float(denom)) * 100.0)
        if turns:
            turnover = float(np.mean(turns))

    return {
        "avg_daily_picks": _clean_float(avg_picks, 2) or 0.0,
        "max_daily_picks": int(max_picks),
        "turnover_pct": _clean_float(turnover, 2),
        "distinct_stocks": int(len(all_stocks)),
    }


def _summarize_regime_and_year(
    *,
    net_returns: np.ndarray,
    gross_returns: np.ndarray,
    exit_dates: np.ndarray,
    signal_dates: np.ndarray,
    trade_directions: np.ndarray,
    regimes: np.ndarray,
    years: np.ndarray,
    strategy_direction: str,
    horizon_days: float,
    benchmark_by_date: dict[str, float] | None = None,
    benchmark_values: np.ndarray | None = None,
    holding_bars: np.ndarray | None = None,
    horizon_days_col: np.ndarray | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], int, int]:
    valid = np.isfinite(net_returns)
    if not valid.any():
        return {}, {}, 0, 0

    r = net_returns[valid]
    g = gross_returns[valid]
    ed = exit_dates[valid]
    sd = signal_dates[valid]
    td = trade_directions[valid]
    reg = regimes[valid]
    yr = years[valid]
    hb = holding_bars[valid] if holding_bars is not None else None
    bv = np.asarray(benchmark_values, dtype=np.float64)[valid] if benchmark_values is not None else None
    hd_col = np.asarray(horizon_days_col, dtype=np.float64)[valid] if horizon_days_col is not None else None

    def _sub_horizon_days(idx_arr: np.ndarray) -> float:
        if hd_col is not None:
            sub_hd = hd_col[idx_arr]
            fin_hd = sub_hd[np.isfinite(sub_hd) & (sub_hd > 0.0)]
            if fin_hd.size > 0:
                hd_mean = _safe_array_mean(fin_hd)
                if hd_mean is not None:
                    return max(1.0, hd_mean)
        return horizon_days

    by_regime: dict[str, dict[str, Any]] = {}
    reg_strs = np.asarray([str(x) if x is not None and str(x) != "nan" else "unknown" for x in reg], dtype=object)
    for reg_name in sorted(set(reg_strs.tolist())):
        idx = np.flatnonzero(reg_strs == reg_name)
        if idx.size == 0:
            continue
        m = compute_horizon_metrics(
            r[idx],
            g[idx],
            ed[idx],
            sd[idx],
            trade_directions=td[idx],
            strategy_direction=strategy_direction,
            horizon_days=_sub_horizon_days(idx),
            benchmark_by_date=benchmark_by_date,
            benchmark_values=bv[idx] if bv is not None else None,
            holding_bars=hb[idx] if hb is not None else None,
        )
        reg_key = str(reg_name)
        by_regime[reg_key] = {
            "regime": reg_key,
            "sample_count": m["sample_count"],
            "win_rate_pct": m["win_rate_pct"],
            "avg_net_return_pct": m["avg_net_return_pct"],
            "median_net_return_pct": m["median_net_return_pct"],
            "benchmark_return_pct": m["benchmark_return_pct"],
            "excess_return_pct": m["excess_return_pct"],
            "profit_factor": m["profit_factor"],
            "payoff_ratio": m["payoff_ratio"],
            "daily_t_stat": m["daily_t_stat"],
            "sleeve_max_drawdown_pct": m["sleeve_max_drawdown_pct"],
        }

    by_year: dict[str, dict[str, Any]] = {}
    positive_years = 0
    valid_yr = np.isfinite(yr)
    if valid_yr.any():
        yr_ints = yr[valid_yr].astype(np.int64)
        for y_val in sorted(set(yr_ints.tolist())):
            idx = np.flatnonzero(valid_yr & (yr == float(y_val)))
            if idx.size == 0:
                continue
            unrounded_mean = _safe_array_mean(r[idx])
            if unrounded_mean is not None and unrounded_mean > 0.0:
                positive_years += 1
            m = compute_horizon_metrics(
                r[idx],
                g[idx],
                ed[idx],
                sd[idx],
                trade_directions=td[idx],
                strategy_direction=strategy_direction,
                horizon_days=_sub_horizon_days(idx),
                benchmark_by_date=benchmark_by_date,
                benchmark_values=bv[idx] if bv is not None else None,
                holding_bars=hb[idx] if hb is not None else None,
            )
            y_int = int(y_val)
            by_year[str(y_int)] = {
                "year": y_int,
                "sample_count": m["sample_count"],
                "win_rate_pct": m["win_rate_pct"],
                "avg_net_return_pct": m["avg_net_return_pct"],
                "median_net_return_pct": m["median_net_return_pct"],
                "benchmark_return_pct": m["benchmark_return_pct"],
                "excess_return_pct": m["excess_return_pct"],
                "profit_factor": m["profit_factor"],
                "daily_t_stat": m["daily_t_stat"],
                "sleeve_max_drawdown_pct": m["sleeve_max_drawdown_pct"],
            }

    return by_regime, by_year, positive_years, len(by_year)


# ---------------------------------------------------------------------------
# Price Index, Adjusted Prices & Equal-Weight Liquid Benchmark
# ---------------------------------------------------------------------------


@dataclass
class StockPriceSeries:
    stock_id: str
    dates: list[str]
    date_to_idx: dict[str, int]
    date_ordinals: np.ndarray
    opens: np.ndarray
    highs: np.ndarray
    lows: np.ndarray
    closes: np.ndarray
    volumes: np.ndarray
    eval_opens: np.ndarray
    eval_highs: np.ndarray
    eval_lows: np.ndarray
    eval_closes: np.ndarray
    discontinuity: np.ndarray
    segment_id: np.ndarray
    eval_discontinuity: np.ndarray
    eval_segment_id: np.ndarray
    adjusted_applied: bool = False


class ForwardPriceIndex:
    """In-memory OHLCV forward-outcome index across ALL kline_technical symbols (equities + ETFs)."""

    def __init__(self, series_by_stock: dict[str, StockPriceSeries]) -> None:
        self.series_by_stock = series_by_stock
        self.stock_ids: set[str] = set(series_by_stock)
        active_by_date: dict[str, set[str]] = {}
        all_dates: set[str] = set()
        for sid, ser in series_by_stock.items():
            for d_iso in ser.dates:
                all_dates.add(d_iso)
                s_set = active_by_date.get(d_iso)
                if s_set is None:
                    active_by_date[d_iso] = {sid}
                else:
                    s_set.add(sid)
        self.active_sids_by_date = active_by_date
        self.all_dates_iso: list[str] = sorted(all_dates)
        self.date_to_code: dict[str, int] = {d_iso: idx for idx, d_iso in enumerate(self.all_dates_iso)}
        d_map = self.date_to_code
        self.date_codes_by_stock: dict[str, np.ndarray] = {
            sid: np.fromiter((d_map[d_iso] for d_iso in ser.dates), dtype=np.int32, count=len(ser.dates))
            for sid, ser in series_by_stock.items()
        }

    def get(self, stock_id: str) -> StockPriceSeries | None:
        return self.series_by_stock.get(str(stock_id))


def _is_entry_limit_up_locked(
    entry_open: float,
    entry_high: float,
    entry_low: float,
    prev_close: float,
) -> bool:
    if not (math.isfinite(entry_open) and math.isfinite(prev_close) and prev_close > 0.0):
        return False
    limit_thr = prev_close * 1.095
    is_limit = (
        round(entry_open, 8) >= limit_thr
        if math.isfinite(limit_thr)
        else (entry_open / prev_close) >= 1.095
    )
    return is_limit and entry_high == entry_low


def _is_exit_limit_down_locked(
    exit_open: float,
    exit_high: float,
    exit_low: float,
    exit_close: float,
    prev_close: float,
) -> bool:
    if not (
        math.isfinite(exit_open)
        and math.isfinite(exit_close)
        and math.isfinite(prev_close)
        and prev_close > 0.0
    ):
        return False
    return (
        round(exit_open, 8) <= prev_close * 0.905
        and round(exit_close, 8) <= prev_close * 0.905
        and exit_high == exit_low
    )


def _compute_discontinuity_and_segments(
    ordinals: np.ndarray,
    closes: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    n = closes.size
    disc = np.zeros(n, dtype=bool)
    if n > 1:
        gaps = ordinals[1:] - ordinals[:-1]
        with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
            raw_ret = (closes[1:] - closes[:-1]) / closes[:-1] * 100.0
            disc[1:] = (gaps > RESEARCH_MAX_CONSECUTIVE_GAP_DAYS) | (
                np.abs(raw_ret) > (RESEARCH_MAX_ABS_RAW_RETURN_PCT + 1e-9)
            )
    seg = np.cumsum(disc.astype(np.int32), dtype=np.int32)
    return disc, seg


def _load_adjusted_research_map(
    db: Session,
    existing_tables: set[str],
    table_columns: dict[str, set[str]],
    *,
    load_start: date,
    as_of: date,
) -> tuple[dict[tuple[str, str], float], dict[str, Any]]:
    if "kline_adjusted_research" not in existing_tables:
        return {}, {
            "requested": True,
            "available": False,
            "status": "unavailable",
            "reason": "kline_adjusted_research_table_missing",
            "matched_rows": 0,
            "dividend_events": 0,
            "split_events": 0,
        }
    cols = table_columns.get("kline_adjusted_research", set())
    if not {"stock_id", "date", "adj_close"} <= cols:
        return {}, {
            "requested": True,
            "available": False,
            "status": "unavailable",
            "reason": "kline_adjusted_research_missing_required_columns",
            "matched_rows": 0,
            "dividend_events": 0,
            "split_events": 0,
        }
    div_expr = "dividend" if "dividend" in cols else "NULL"
    split_expr = "split_ratio" if "split_ratio" in cols else "NULL"
    rows = db.execute(
        text(
            f"""
            SELECT stock_id, date, adj_close, {div_expr}, {split_expr}
            FROM kline_adjusted_research
            WHERE date BETWEEN :sd AND :ed
              AND adj_close IS NOT NULL AND adj_close > 0
            """
        ),
        {"sd": load_start.isoformat(), "ed": as_of.isoformat()},
    ).fetchall()
    adj_map: dict[tuple[str, str], float] = {}
    div_events = 0
    split_events = 0
    for r in rows:
        if not r or not r[0] or r[1] is None or r[2] is None:
            continue
        try:
            adj_val = float(r[2])
        except (TypeError, ValueError):
            continue
        if not math.isfinite(adj_val) or adj_val <= 0.0:
            continue
        d_iso = _canonical_date_str(r[1])
        if d_iso is None:
            continue
        adj_map[(str(r[0]), d_iso)] = adj_val
        if r[3] is not None:
            try:
                div_val = float(r[3])
                if math.isfinite(div_val) and div_val > 0.0:
                    div_events += 1
            except (TypeError, ValueError):
                pass
        if r[4] is not None:
            try:
                sp = float(r[4])
                if math.isfinite(sp) and sp > 0.0 and abs(sp - 1.0) > 1e-6:
                    split_events += 1
            except (TypeError, ValueError):
                pass
    if not adj_map:
        return {}, {
            "requested": True,
            "available": False,
            "status": "unavailable",
            "reason": "kline_adjusted_research_empty_in_window",
            "matched_rows": 0,
            "dividend_events": 0,
            "split_events": 0,
        }
    return adj_map, {
        "requested": True,
        "available": True,
        "status": "applied",
        "reason": None,
        "matched_rows": len(adj_map),
        "dividend_events": div_events,
        "split_events": split_events,
    }


def _load_kline_and_price_index(
    db: Session,
    existing_tables: set[str],
    table_columns: dict[str, set[str]],
    *,
    as_of: date,
    start_date: date | None,
    include_adjusted: bool,
    warmup_calendar_days: int = WARMUP_CALENDAR_DAYS,
) -> tuple[ForwardPriceIndex, pd.DataFrame, set[str], dict[str, Any]]:
    """Load ALL valid positive OHLCV rows once for ForwardPriceIndex & 4-digit equity DataFrame."""
    if "kline_technical" not in existing_tables:
        empty_df = pd.DataFrame(columns=["stock_id", "date", "open", "high", "low", "close", "volume"])
        adj_meta = (
            {
                "requested": True,
                "available": False,
                "status": "unavailable",
                "reason": "no_kline_technical_table",
            }
            if include_adjusted
            else {"requested": False, "available": False, "status": "not_requested"}
        )
        return ForwardPriceIndex({}), empty_df, set(), adj_meta

    effective_warmup_days = max(WARMUP_CALENDAR_DAYS, int(warmup_calendar_days))
    if start_date is not None:
        try:
            load_start = start_date - timedelta(days=effective_warmup_days)
        except OverflowError:
            load_start = date.min
    else:
        try:
            load_start = as_of - timedelta(days=365 * 10 + WARMUP_CALENDAR_DAYS)
        except OverflowError:
            load_start = date.min

    equity_sids: set[str] = set()
    if "stock_basic" in existing_tables:
        eq_rows = db.execute(
            text(
                """
                SELECT stock_id FROM stock_basic
                WHERE LENGTH(stock_id) = 4 AND stock_id GLOB '[0-9][0-9][0-9][0-9]'
                """
            )
        ).fetchall()
        equity_sids = {str(r[0]) for r in eq_rows if r and r[0]}

    rows = db.execute(
        text(
            """
            SELECT stock_id, date, open, high, low, close, volume
            FROM kline_technical
            WHERE date BETWEEN :sd AND :ed
              AND open IS NOT NULL AND high IS NOT NULL AND low IS NOT NULL AND close IS NOT NULL
              AND open > 0 AND high > 0 AND low > 0 AND close > 0
              AND volume IS NOT NULL AND volume > 0
            ORDER BY stock_id, date
            """
        ),
        {"sd": load_start.isoformat(), "ed": as_of.isoformat()},
    ).fetchall()

    adj_map: dict[tuple[str, str], float] = {}
    if include_adjusted:
        adj_map, adj_meta = _load_adjusted_research_map(
            db, existing_tables, table_columns, load_start=load_start, as_of=as_of
        )
    else:
        adj_meta = {"requested": False, "available": False, "status": "not_requested"}

    if not rows:
        empty_df = pd.DataFrame(columns=["stock_id", "date", "open", "high", "low", "close", "volume"])
        return ForwardPriceIndex({}), empty_df, equity_sids, adj_meta

    all_df = pd.DataFrame(rows, columns=["stock_id", "date", "open", "high", "low", "close", "volume"])
    all_df["stock_id"] = all_df["stock_id"].astype(str)
    all_df["date_iso"] = [_canonical_date_str(v) for v in all_df["date"]]
    # Precompute valid date ordinals ONCE across unique date strings (eliminates N_stocks * D fromisoformat calls)
    ord_by_iso: dict[str, int] = {}
    for d_iso in all_df["date_iso"].dropna().unique().tolist():
        try:
            ord_by_iso[str(d_iso)] = date.fromisoformat(str(d_iso)).toordinal()
        except (ValueError, OverflowError):
            continue
    all_df["_date_ord"] = all_df["date_iso"].map(ord_by_iso)
    for col in ("open", "high", "low", "close", "volume"):
        all_df[col] = pd.to_numeric(all_df[col], errors="coerce").astype(np.float64)
    ohlcv_np = all_df[["open", "high", "low", "close", "volume"]].to_numpy(dtype=np.float64)
    valid = (
        all_df["_date_ord"].notna().to_numpy()
        & np.isfinite(ohlcv_np).all(axis=1)
        & (ohlcv_np > 0.0).all(axis=1)
    )
    all_df = all_df.loc[valid].sort_values(["stock_id", "date_iso"]).drop_duplicates(
        subset=["stock_id", "date_iso"], keep="last"
    ).reset_index(drop=True)

    series_by_stock: dict[str, StockPriceSeries] = {}
    adjusted_stocks = 0
    unadjusted_stocks = 0

    sids_col = all_df["stock_id"].to_numpy()
    dates_col = all_df["date_iso"].to_numpy()
    ords_col = all_df["_date_ord"].to_numpy(dtype=np.int32)
    opens_col = all_df["open"].to_numpy(dtype=np.float64)
    highs_col = all_df["high"].to_numpy(dtype=np.float64)
    lows_col = all_df["low"].to_numpy(dtype=np.float64)
    closes_col = all_df["close"].to_numpy(dtype=np.float64)
    vols_col = all_df["volume"].to_numpy(dtype=np.float64)

    n_all = len(all_df)
    if n_all == 0:
        empty_df = pd.DataFrame(columns=["stock_id", "date", "open", "high", "low", "close", "volume"])
        return ForwardPriceIndex({}), empty_df, equity_sids, adj_meta
    changed = np.empty(n_all, dtype=bool)
    changed[0] = True
    if n_all > 1:
        changed[1:] = sids_col[1:] != sids_col[:-1]
    starts = np.flatnonzero(changed)
    ends = np.append(starts[1:], n_all)

    for gs, ge in zip(starts, ends):
        sid = str(sids_col[gs])
        d_list = dates_col[gs:ge].tolist()
        d_to_idx = {d_s: idx for idx, d_s in enumerate(d_list)}
        ords = ords_col[gs:ge].copy()
        o_arr = opens_col[gs:ge].copy()
        h_arr = highs_col[gs:ge].copy()
        l_arr = lows_col[gs:ge].copy()
        c_arr = closes_col[gs:ge].copy()
        v_arr = vols_col[gs:ge].copy()

        disc, seg = _compute_discontinuity_and_segments(ords, c_arr)

        eval_o, eval_h, eval_l, eval_c = o_arr, h_arr, l_arr, c_arr
        eval_disc, eval_seg = disc, seg
        applied_adj = False
        if include_adjusted and adj_meta.get("available"):
            # Require complete valid adj_close coverage across ALL loaded rows (warmup + eval)
            # so missing warmup bars are never spliced/backfilled into synthetic split jumps.
            factors = np.full(len(d_list), np.nan, dtype=np.float64)
            complete = len(d_list) > 0
            with np.errstate(over="ignore", under="ignore", invalid="ignore"):
                for i_pos, d_s in enumerate(d_list):
                    adj_c = adj_map.get((sid, d_s))
                    if adj_c is not None and math.isfinite(adj_c) and adj_c > 0.0:
                        factor = float(adj_c / c_arr[i_pos])
                        if math.isfinite(factor) and factor > 0.0:
                            factors[i_pos] = factor
                        else:
                            complete = False
                            break
                    else:
                        complete = False
                        break
                if complete:
                    cand_o = o_arr * factors
                    cand_h = h_arr * factors
                    cand_l = l_arr * factors
                    cand_c = c_arr * factors
                    all_valid = (
                        bool(np.isfinite(cand_o).all())
                        and bool(np.isfinite(cand_h).all())
                        and bool(np.isfinite(cand_l).all())
                        and bool(np.isfinite(cand_c).all())
                        and bool((cand_o > 0.0).all())
                        and bool((cand_h > 0.0).all())
                        and bool((cand_l > 0.0).all())
                        and bool((cand_c > 0.0).all())
                    )
                    if all_valid:
                        eval_o = cand_o
                        eval_h = cand_h
                        eval_l = cand_l
                        eval_c = cand_c
                        eval_disc, eval_seg = _compute_discontinuity_and_segments(ords, eval_c)
                        applied_adj = True
                        adjusted_stocks += 1
                    else:
                        unadjusted_stocks += 1
                else:
                    unadjusted_stocks += 1

        series_by_stock[sid] = StockPriceSeries(
            stock_id=sid,
            dates=d_list,
            date_to_idx=d_to_idx,
            date_ordinals=ords,
            opens=o_arr,
            highs=h_arr,
            lows=l_arr,
            closes=c_arr,
            volumes=v_arr,
            eval_opens=eval_o,
            eval_highs=eval_h,
            eval_lows=eval_l,
            eval_closes=eval_c,
            discontinuity=disc,
            segment_id=seg,
            eval_discontinuity=eval_disc,
            eval_segment_id=eval_seg,
            adjusted_applied=applied_adj,
        )

    if include_adjusted and adj_meta.get("available"):
        adj_meta["adjusted_stocks"] = adjusted_stocks
        adj_meta["unadjusted_stocks"] = unadjusted_stocks
        if adjusted_stocks == 0:
            adj_meta["available"] = False
            adj_meta["status"] = "unavailable"
            adj_meta["reason"] = "no_stock_with_complete_adjusted_coverage"

    # Build 4-digit equity DataFrame for strategy_lab.build_kline_features
    if equity_sids:
        eq_mask = all_df["stock_id"].isin(equity_sids)
    else:
        eq_mask = all_df["stock_id"].str.match(r"^\d{4}$")
        equity_sids = set(all_df.loc[eq_mask, "stock_id"].unique().tolist())

    eq_df = all_df.loc[eq_mask, ["stock_id", "date_iso", "open", "high", "low", "close", "volume"]].rename(
        columns={"date_iso": "date"}
    ).reset_index(drop=True)

    return ForwardPriceIndex(series_by_stock), eq_df, equity_sids, adj_meta


def compute_equal_weight_benchmark(
    price_index: ForwardPriceIndex,
    equity_sids: set[str],
    *,
    eval_start_iso: str | None,
    eval_end_iso: str | None,
    horizons: Sequence[int],
    use_adjusted: bool = False,
) -> tuple[dict[str, Any], dict[int, dict[str, float]]]:
    """Compute equal-weight liquid 4-digit Taiwan equity passive gross benchmark (vectorized O(N*H))."""
    all_dates = price_index.all_dates_iso
    n_dates = len(all_dates)
    has_1d = 1 in horizons

    def _collect(min_vol: float) -> tuple[
        dict[int, np.ndarray],
        dict[int, np.ndarray],
        np.ndarray,
        np.ndarray,
        np.ndarray,
        np.ndarray,
    ]:
        sum_by_h = {h: np.zeros(n_dates, dtype=np.float64) for h in horizons}
        cnt_by_h = {h: np.zeros(n_dates, dtype=np.int64) for h in horizons}
        ctc_sum = np.zeros(n_dates, dtype=np.float64)
        ctc_cnt = np.zeros(n_dates, dtype=np.int64)
        gap_sum = np.zeros(n_dates, dtype=np.float64)
        gap_cnt = np.zeros(n_dates, dtype=np.int64)
        if n_dates == 0:
            return sum_by_h, cnt_by_h, ctc_sum, ctc_cnt, gap_sum, gap_cnt

        codes_map = price_index.date_codes_by_stock
        for sid in sorted(equity_sids):
            ser = price_index.get(sid)
            if ser is None or len(ser.dates) < 2:
                continue
            n = len(ser.dates)
            lo = bisect_left(ser.dates, eval_start_iso) if eval_start_iso is not None else 0
            hi = bisect_right(ser.dates, eval_end_iso) if eval_end_iso is not None else n
            if hi > n - 1:
                hi = n - 1
            if lo >= hi:
                continue

            raw_o, raw_h, raw_l, raw_c, vols = ser.opens, ser.highs, ser.lows, ser.closes, ser.volumes
            adj_on = use_adjusted and ser.adjusted_applied
            eval_o = ser.eval_opens if adj_on else raw_o
            eval_h = ser.eval_highs if adj_on else raw_h
            eval_l = ser.eval_lows if adj_on else raw_l
            eval_c = ser.eval_closes if adj_on else raw_c
            disc = ser.eval_discontinuity if adj_on else ser.discontinuity
            seg = ser.eval_segment_id if adj_on else ser.segment_id

            eo_n = eval_o[lo + 1 : hi + 1]
            eh_n = eval_h[lo + 1 : hi + 1]
            el_n = eval_l[lo + 1 : hi + 1]
            ec_t = eval_c[lo:hi]
            seg_t = seg[lo:hi]
            seg_n = seg[lo + 1 : hi + 1]

            with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
                eo_r8 = _py_round_array(eo_n, 8)
                ec_t_lim = ec_t * 1.095
                eo_ge_lim = np.where(np.isfinite(ec_t_lim), eo_r8 >= ec_t_lim, (eo_n / ec_t) >= 1.095)
                lim_up = (
                    np.isfinite(eo_n)
                    & np.isfinite(ec_t)
                    & (ec_t > 0.0)
                    & eo_ge_lim
                    & (eh_n == el_n)
                )
                base_ok = (
                    (vols[lo:hi] >= min_vol)
                    & (~disc[lo:hi])
                    & (seg_n == seg_t)
                    & (~lim_up)
                    & np.isfinite(eo_n)
                    & (eo_n > 0.0)
                    & (eo_r8 > 0.0)
                )
                if not base_ok.any():
                    continue

                t_abs = np.flatnonzero(base_ok) + lo
                d_codes = codes_map[sid][t_abs]
                entry_o = eval_o[t_abs + 1]
                seg_valid = seg[t_abs]

                for h in horizons:
                    x_abs = t_abs + h
                    in_b = x_abs < n
                    if not in_b.any():
                        continue
                    x_sub = x_abs[in_b]
                    ex_c = eval_c[x_sub]
                    ok_h = (seg[x_sub] == seg_valid[in_b]) & np.isfinite(ex_c) & (ex_c > 0.0)
                    if not ok_h.any():
                        continue
                    c_h = d_codes[in_b][ok_h]
                    eo_h = entry_o[in_b][ok_h]
                    ec_h = ex_c[ok_h]
                    rets = (ec_h / eo_h - 1.0) * 100.0
                    fin_r = np.isfinite(rets)
                    if fin_r.any():
                        # Each stock has strictly unique dates => c_h indices are unique within a stock.
                        sum_by_h[h][c_h[fin_r]] += rets[fin_r]
                        cnt_by_h[h][c_h[fin_r]] += 1
                    if has_1d and h == 1:
                        sig_c = eval_c[t_abs[in_b][ok_h]]
                        ok_sc = np.isfinite(sig_c) & (sig_c > 0.0)
                        if ok_sc.any():
                            c_1 = c_h[ok_sc]
                            sc_1 = sig_c[ok_sc]
                            ctc_vals = (ec_h[ok_sc] / sc_1 - 1.0) * 100.0
                            fin_ctc = np.isfinite(ctc_vals)
                            if fin_ctc.any():
                                ctc_sum[c_1[fin_ctc]] += ctc_vals[fin_ctc]
                                ctc_cnt[c_1[fin_ctc]] += 1
                            gap_vals = (eo_h[ok_sc] / sc_1 - 1.0) * 100.0
                            fin_gap = np.isfinite(gap_vals)
                            if fin_gap.any():
                                gap_sum[c_1[fin_gap]] += gap_vals[fin_gap]
                                gap_cnt[c_1[fin_gap]] += 1
        return sum_by_h, cnt_by_h, ctc_sum, ctc_cnt, gap_sum, gap_cnt

    sum_by_h, cnt_by_h, ctc_sum, ctc_cnt, gap_sum, gap_cnt = _collect(500.0)
    universe_rule = "tw_4digit_liquid_volume_ge_500_non_discontinuous_non_limit_locked_open_next_open_gross"
    if all(int(cnt_by_h[h].sum()) == 0 for h in horizons):
        sum_by_h, cnt_by_h, ctc_sum, ctc_cnt, gap_sum, gap_cnt = _collect(1e-9)
        universe_rule = "tw_4digit_volume_gt_0_non_discontinuous_non_limit_locked_open_next_open_gross_fallback"

    def _safe_arr_mean(arr: np.ndarray) -> float | None:
        fin = arr[np.isfinite(arr)]
        if fin.size == 0:
            return None
        with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
            val = float(fin.mean())
            if not math.isfinite(val):
                val = float((fin / float(fin.size)).sum())
            return val if math.isfinite(val) else None

    def _safe_arr_median(arr: np.ndarray) -> float | None:
        fin = arr[np.isfinite(arr)]
        if fin.size == 0:
            return None
        with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
            m_abs = float(np.max(np.abs(fin)))
            if m_abs > 1e150 and math.isfinite(m_abs):
                val = float(np.median(fin / m_abs)) * m_abs
            else:
                val = float(np.median(fin))
            return val if math.isfinite(val) else None

    daily_bench_by_h: dict[int, dict[str, float]] = {}
    summary_horizons: dict[str, dict[str, Any]] = {}
    for h in horizons:
        cnts = cnt_by_h[h]
        nz_idx = np.flatnonzero(cnts > 0)
        if nz_idx.size > 0:
            with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
                means = sum_by_h[h][nz_idx] / cnts[nz_idx]
            fin_m_mask = np.isfinite(means)
            nz_fin = nz_idx[fin_m_mask]
            means_fin = means[fin_m_mask]
            sizes = cnts[nz_fin]
            daily_means = {all_dates[int(ci)]: float(mv) for ci, mv in zip(nz_fin, means_fin)}
            entry: dict[str, Any] = {
                "date_count": int(nz_fin.size),
                "avg_universe_size": _clean_float(float(sizes.mean()), 1) if sizes.size > 0 else None,
                "avg_return_pct": _clean_float(_safe_arr_mean(means_fin), 3),
                "median_return_pct": _clean_float(_safe_arr_median(means_fin), 3),
                "win_rate_pct": _clean_float(float((means_fin > 0.0).mean() * 100.0), 2) if means_fin.size > 0 else None,
            }
        else:
            daily_means = {}
            entry = {
                "date_count": 0,
                "avg_universe_size": None,
                "avg_return_pct": None,
                "median_return_pct": None,
                "win_rate_pct": None,
            }
        daily_bench_by_h[h] = daily_means
        if h == 1:
            ctc_nz = np.flatnonzero(ctc_cnt > 0)
            gap_nz = np.flatnonzero(gap_cnt > 0)
            with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
                entry["close_to_close_pct"] = (
                    _clean_float(_safe_arr_mean(ctc_sum[ctc_nz] / ctc_cnt[ctc_nz]), 3)
                    if ctc_nz.size > 0
                    else None
                )
                entry["overnight_gap_pct"] = (
                    _clean_float(_safe_arr_mean(gap_sum[gap_nz] / gap_cnt[gap_nz]), 3)
                    if gap_nz.size > 0
                    else None
                )
            entry["open_to_close_pct"] = entry["avg_return_pct"]
        summary_horizons[f"{h}d"] = entry

    return {"universe_rule": universe_rule, "horizons": summary_horizons}, daily_bench_by_h


# ---------------------------------------------------------------------------
# Vectorized PIT strategy_lab:market_view (Bit-for-Bit Parity with _market_view)
# ---------------------------------------------------------------------------


def _py_round_array(arr: np.ndarray, digits: int = 2) -> np.ndarray:
    """Vectorized rounding matching Python's exact dtoa round(x, digits) bit-for-bit."""
    a = np.asarray(arr, dtype=np.float64)
    if digits >= 0:
        with np.errstate(over="ignore", invalid="ignore"):
            # Finite float64 with |x| >= 1e16 is already an exact integer (no fractional part).
            needs_round = np.isfinite(a) & (np.abs(a) < 1e16)
            safe_a = np.where(needs_round, a, 0.0)
            out = np.where(needs_round, np.round(safe_a, digits), a)
            scale = 10.0 ** digits
            if math.isfinite(scale):
                frac = np.abs(safe_a * scale) % 1.0
                half_mask = needs_round & np.isfinite(frac) & (np.abs(frac - 0.5) < 1e-7)
            else:
                half_mask = np.zeros(a.shape, dtype=bool)
    else:
        with np.errstate(over="ignore", invalid="ignore"):
            out = np.round(a, digits)
            half_mask = np.isfinite(a) & (np.abs(a) < 1e300)
    if half_mask.any():
        for i in np.flatnonzero(half_mask):
            out[i] = round(float(a[i]), digits)
    return out


def compute_market_view_history(features: pd.DataFrame) -> dict[str, np.ndarray]:
    """Vectorized PIT equivalent of strategy_lab._market_view across every historical bar.

    Reproduces strategy_lab._market_view(stock_history_up_to_t) bit-for-bit using
    trailing OHLCV features weighted dynamically by ``strategy_lab._MARKET_VIEW_WEIGHTS``
    (M3 calibrated: annual_high_proximity 0.27 + defensive low-volatility 0.63;
    legacy trend_score and signed_volume_score remain computed and returned for
    strategy_optimizer.py backward compatibility).
    """
    n_rows = len(features)
    if n_rows == 0:
        return {
            "score": np.empty(0, dtype=np.float64),
            "raw_weighted": np.empty(0, dtype=np.float64),
            "is_bullish": np.empty(0, dtype=bool),
            "stance": np.empty(0, dtype=object),
            "confidence": np.empty(0, dtype=object),
            "coverage_ratio": np.empty(0, dtype=np.float64),
            "available_weight": np.empty(0, dtype=np.float64),
            "quarantined": np.empty(0, dtype=bool),
            "trend_score": np.empty(0, dtype=np.float64),
            "signed_volume_score": np.empty(0, dtype=np.float64),
            "annual_high_proximity_score": np.empty(0, dtype=np.float64),
            "volatility_score": np.empty(0, dtype=np.float64),
            "tie_breaker_used": np.empty(0, dtype=object),
        }

    open_arr = pd.to_numeric(features["open"], errors="coerce").to_numpy(dtype=np.float64)
    close_arr = pd.to_numeric(features["close"], errors="coerce").to_numpy(dtype=np.float64)
    vol_arr = pd.to_numeric(features["volume"], errors="coerce").to_numpy(dtype=np.float64)
    ma20 = pd.to_numeric(features["ma20"], errors="coerce").to_numpy(dtype=np.float64)
    ma60 = pd.to_numeric(features["ma60"], errors="coerce").to_numpy(dtype=np.float64)
    ma20_slope = pd.to_numeric(features["ma20_slope_pct"], errors="coerce").to_numpy(dtype=np.float64)
    ret20 = pd.to_numeric(features["ret20_pct"], errors="coerce").to_numpy(dtype=np.float64)
    day_ret = pd.to_numeric(features["day_return_pct"], errors="coerce").to_numpy(dtype=np.float64)

    disc_arr = (
        features["research_discontinuity"].fillna(False).to_numpy(dtype=bool)
        if "research_discontinuity" in features.columns
        else np.zeros(n_rows, dtype=bool)
    )
    seg_id = (
        pd.to_numeric(features["research_segment_id"], errors="coerce").fillna(0).to_numpy(dtype=np.int32)
        if "research_segment_id" in features.columns
        else np.zeros(n_rows, dtype=np.int32)
    )
    seg_pos = (
        pd.to_numeric(features["research_segment_position"], errors="coerce").fillna(0).to_numpy(dtype=np.int32)
        if "research_segment_position" in features.columns
        else np.arange(n_rows, dtype=np.int32)
    )
    quarantined = disc_arr | ((seg_id > 0) & ((seg_pos + 1) < RESEARCH_MIN_POST_DISCONTINUITY_BARS))

    # Factor 1: trend (weight 0.35), matching _finite(..., 8) and _scaled_market_view_component
    c_r8 = np.where(np.isfinite(close_arr), _py_round_array(close_arr, 8), np.nan)
    o_r8 = np.where(np.isfinite(open_arr), _py_round_array(open_arr, 8), np.nan)
    m20_r8 = np.where(np.isfinite(ma20), _py_round_array(ma20, 8), np.nan)
    m60_r8 = np.where(np.isfinite(ma60), _py_round_array(ma60, 8), np.nan)
    slope_r8 = np.where(np.isfinite(ma20_slope), _py_round_array(ma20_slope, 8), np.nan)
    ret20_r8 = np.where(np.isfinite(ret20), _py_round_array(ret20, 8), np.nan)
    day_ret_r8 = np.where(np.isfinite(day_ret), _py_round_array(day_ret, 8), np.nan)

    with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
        v1 = np.where(np.isfinite(c_r8) & np.isfinite(m20_r8) & (m20_r8 > 0.0), (c_r8 / m20_r8 - 1.0) * 100.0, np.nan)
        v2 = np.where(np.isfinite(m20_r8) & np.isfinite(m60_r8) & (m60_r8 > 0.0), (m20_r8 / m60_r8 - 1.0) * 100.0, np.nan)
        c1 = np.where(np.isfinite(v1), np.clip(_py_round_array(v1, 8) / 8.0 * 100.0, -100.0, 100.0), np.nan)
        c2 = np.where(np.isfinite(v2), np.clip(_py_round_array(v2, 8) / 8.0 * 100.0, -100.0, 100.0), np.nan)
        c3 = np.where(np.isfinite(slope_r8), np.clip(slope_r8 / 0.5 * 100.0, -100.0, 100.0), np.nan)
        c4 = np.where(np.isfinite(ret20_r8), np.clip(ret20_r8 / 15.0 * 100.0, -100.0, 100.0), np.nan)

    cnt_t = (
        np.isfinite(c1).astype(np.int32)
        + np.isfinite(c2).astype(np.int32)
        + np.isfinite(c3).astype(np.int32)
        + np.isfinite(c4).astype(np.int32)
    )
    sum_t = np.nan_to_num(c1) + np.nan_to_num(c2) + np.nan_to_num(c3) + np.nan_to_num(c4)
    has_trend = (~quarantined) & (cnt_t > 0)
    raw_trend = np.where(has_trend, sum_t / np.maximum(cnt_t, 1), np.nan)
    trend_score = _py_round_array(raw_trend, 2)

    # Factor 2: signed_volume (weight 0.15, min_periods=5 over last 20 diffs within segment)
    # Detect in O(N) whether rows are already contiguously grouped by stock_id with
    # non-decreasing date within each group (zero-copy fast path for build_kline_features);
    # otherwise stably sort by (stock_id, date), compute on sorted slices, and scatter back.
    sids_arr = features["stock_id"].astype(str).to_numpy()
    stock_changed = np.empty(n_rows, dtype=bool)
    stock_changed[0] = True
    if n_rows > 1:
        stock_changed[1:] = sids_arr[1:] != sids_arr[:-1]
    raw_starts = np.flatnonzero(stock_changed)
    is_contiguous = len(set(sids_arr[raw_starts].tolist())) == int(raw_starts.size)

    has_date_col = "date" in features.columns
    date_ns: np.ndarray | None = None
    is_date_monotonic = True
    if has_date_col and n_rows > 1:
        dt_vals = pd.to_datetime(features["date"], errors="coerce").to_numpy(dtype="datetime64[ns]").view(np.int64)
        nat_mask = dt_vals == np.iinfo(np.int64).min
        if nat_mask.any():
            date_ns = np.where(nat_mask, np.iinfo(np.int64).max, dt_vals)
        else:
            date_ns = dt_vals
        if is_contiguous:
            same_stock_adj = ~stock_changed[1:]
            is_date_monotonic = bool(np.all((~same_stock_adj) | (date_ns[1:] >= date_ns[:-1])))

    need_reorder = (not is_contiguous) or (not is_date_monotonic)
    if need_reorder:
        _, sids_codes = np.unique(sids_arr, return_inverse=True)
        if date_ns is not None:
            order = np.lexsort((np.arange(n_rows, dtype=np.int64), date_ns, sids_codes))
        else:
            order = np.argsort(sids_codes, kind="mergesort")
        sids_w = sids_arr[order]
        close_w = close_arr[order]
        vol_w = vol_arr[order]
        seg_w = seg_id[order]
        quar_w = quarantined[order]
        w_changed = np.empty(n_rows, dtype=bool)
        w_changed[0] = True
        if n_rows > 1:
            w_changed[1:] = sids_w[1:] != sids_w[:-1]
        slice_starts = np.flatnonzero(w_changed)
        slice_ends = np.append(slice_starts[1:], n_rows)
    else:
        order = None
        close_w = close_arr
        vol_w = vol_arr
        seg_w = seg_id
        quar_w = quarantined
        slice_starts = raw_starts
        slice_ends = np.append(slice_starts[1:], n_rows)

    sv_raw_w = np.full(n_rows, np.nan, dtype=np.float64)
    for gs, ge in zip(slice_starts, slice_ends):
        g_len = ge - gs
        g_close = close_w[gs:ge]
        g_vol = vol_w[gs:ge]
        g_seg = seg_w[gs:ge]

        # Match strategy_lab._market_view(slice.iloc[:k+1]) bit-for-bit on full,
        # date-sliced, interleaved, non-contiguous, and unsorted features slices.
        seg_new = np.empty(g_len, dtype=bool)
        seg_new[0] = True
        if g_len > 1:
            seg_new[1:] = g_seg[1:] != g_seg[:-1]

        g_diff = np.full(g_len, np.nan, dtype=np.float64)
        if g_len > 1:
            g_diff[1:] = np.where(~seg_new[1:], g_close[1:] - g_close[:-1], np.nan)
        with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
            g_valid = np.isfinite(g_diff) & np.isfinite(g_vol) & (g_vol > 0.0)
            max_gv = float(np.max(g_vol[g_valid])) if g_valid.any() else 0.0
            g_vol_s = (g_vol / max_gv) if (math.isfinite(max_gv) and max_gv > 1e100) else g_vol
            g_sv_elem = np.where(g_valid, np.sign(g_diff) * g_vol_s, 0.0)
            g_v_elem = np.where(g_valid, g_vol_s, 0.0)
            g_cnt_elem = g_valid.astype(np.int32)

            cs_sv = np.empty(g_len + 1, dtype=np.float64)
            cs_v = np.empty(g_len + 1, dtype=np.float64)
            cs_c = np.empty(g_len + 1, dtype=np.int32)
            cs_sv[0] = 0.0
            cs_v[0] = 0.0
            cs_c[0] = 0
            np.cumsum(g_sv_elem, out=cs_sv[1:])
            np.cumsum(g_v_elem, out=cs_v[1:])
            np.cumsum(g_cnt_elem, out=cs_c[1:])

            local_idx = np.arange(g_len, dtype=np.int32)
            local_seg_start = np.maximum.accumulate(np.where(seg_new, local_idx, 0)).astype(np.int32)
            win_start = np.maximum(0, np.maximum(local_seg_start, local_idx - 19))

            obs = cs_c[local_idx + 1] - cs_c[win_start]
            num = cs_sv[local_idx + 1] - cs_sv[win_start]
            den = cs_v[local_idx + 1] - cs_v[win_start]
            ok = (~quar_w[gs:ge]) & (obs >= 5) & np.isfinite(den) & (den > 0.0)
            sv_raw_w[gs:ge] = np.where(ok, (num / np.where(ok, den, 1.0)) * 100.0, np.nan)

    if order is not None:
        sv_raw = np.empty(n_rows, dtype=np.float64)
        sv_raw[order] = sv_raw_w
    else:
        sv_raw = sv_raw_w
    sv_score = _py_round_array(sv_raw, 2)

    # Factor 3: annual_high_proximity (float64 exact close / annual_high252)
    ah252_arr = (
        pd.to_numeric(features["annual_high252"], errors="coerce").to_numpy(dtype=np.float64)
        if "annual_high252" in features.columns
        else np.full(n_rows, np.nan, dtype=np.float64)
    )
    with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
        ahp_ratio = np.where(
            (~quarantined) & np.isfinite(close_arr) & np.isfinite(ah252_arr) & (ah252_arr > 0.0),
            close_arr / ah252_arr,
            np.nan,
        )
        ahp_raw = np.where(
            np.isfinite(ahp_ratio),
            np.clip(
                (ahp_ratio - strategy_lab.ANNUAL_HIGH_PROXIMITY_CENTER)
                / strategy_lab.ANNUAL_HIGH_PROXIMITY_HALF_WIDTH
                * 100.0,
                -100.0,
                100.0,
            ),
            np.nan,
        )
    ahp_score = _py_round_array(ahp_raw, 2)

    # Factor 4: defensive downside semi-volatility cross-sectional rank score
    if "volatility20_market_score" in features.columns:
        vol_raw = pd.to_numeric(features["volatility20_market_score"], errors="coerce").to_numpy(dtype=np.float64)
    elif "downside_volatility20" in features.columns and "date" in features.columns:
        vol_raw = strategy_lab._compute_volatility_market_score(
            features["date"],
            features["downside_volatility20"],
            disc_arr,
        )
    elif "volatility20" in features.columns and "date" in features.columns:
        vol_raw = strategy_lab._compute_volatility_market_score(
            features["date"],
            features["volatility20"],
            disc_arr,
        )
    else:
        vol_raw = np.full(n_rows, np.nan, dtype=np.float64)
    vol_raw = np.where(~quarantined, vol_raw, np.nan)
    vol_score = _py_round_array(vol_raw, 2)

    w_t_cfg = float(strategy_lab._MARKET_VIEW_WEIGHTS.get("trend", 0.0))
    w_s_cfg = float(strategy_lab._MARKET_VIEW_WEIGHTS.get("signed_volume", 0.0))
    w_a_cfg = float(strategy_lab._MARKET_VIEW_WEIGHTS.get("annual_high_proximity", 0.0))
    w_v_cfg = float(strategy_lab._MARKET_VIEW_WEIGHTS.get("volatility", 0.0))

    w_t = np.where(np.isfinite(trend_score) & (w_t_cfg > 0.0), w_t_cfg, 0.0)
    w_s = np.where(np.isfinite(sv_score) & (w_s_cfg > 0.0), w_s_cfg, 0.0)
    w_a = np.where(np.isfinite(ahp_score) & (w_a_cfg > 0.0), w_a_cfg, 0.0)
    w_v = np.where(np.isfinite(vol_score) & (w_v_cfg > 0.0), w_v_cfg, 0.0)
    avail_w = np.where(quarantined, 0.0, w_t + w_s + w_a + w_v)
    total_w = float(sum(strategy_lab._MARKET_VIEW_WEIGHTS.values()))

    with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
        weighted_num = (
            np.nan_to_num(trend_score) * w_t
            + np.nan_to_num(sv_score) * w_s
            + np.nan_to_num(ahp_score) * w_a
            + np.nan_to_num(vol_score) * w_v
        )
        raw_weighted = np.where(
            (~quarantined) & (avail_w > 0.0),
            weighted_num / np.where(avail_w > 0.0, avail_w, 1.0),
            0.0,
        )

    # Tie-breaker cascade when abs(raw_weighted) <= 1e-12
    with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
        intraday = np.where(np.isfinite(c_r8) & np.isfinite(o_r8) & (o_r8 > 0.0), (c_r8 / o_r8 - 1.0) * 100.0, np.nan)
    t1_valid = np.isfinite(ret20_r8) & (ret20_r8 != 0.0)
    t2_valid = np.isfinite(day_ret_r8) & (day_ret_r8 != 0.0)
    t3_valid = np.isfinite(intraday) & (intraday != 0.0)
    tie_val = np.where(t1_valid, ret20_r8, np.where(t2_valid, day_ret_r8, np.where(t3_valid, intraday, 0.0)))
    tie_bullish = tie_val > 0.0
    tie_used = np.where(
        quarantined,
        "data_quality_fail_safe",
        np.where(
            np.abs(raw_weighted) > 1e-12,
            "weighted_factors",
            np.where(
                t1_valid,
                "return_20d_pct",
                np.where(
                    t2_valid,
                    "day_return_pct",
                    np.where(t3_valid, "intraday_return_pct", "non_positive_default"),
                ),
            ),
        ),
    )

    is_bullish = (~quarantined) & np.where(np.abs(raw_weighted) > 1e-12, raw_weighted > 0.0, tie_bullish)
    stance = np.where(is_bullish, "bullish", "bearish")

    score = np.where(quarantined, 0.0, _py_round_array(raw_weighted, 2))
    score = np.where(score == 0.0, 0.0, score)
    cov_ratio_raw = np.where(quarantined, 0.0, avail_w / total_w)
    cov_ratio = _py_round_array(cov_ratio_raw, 2)
    cov_ratio = np.where(cov_ratio == 0.0, 0.0, cov_ratio)

    abs_w = np.abs(raw_weighted)
    has_ahp = w_a > 0.0
    confidence = np.where(
        quarantined,
        "low",
        np.where(
            has_ahp & (cov_ratio_raw >= 0.50 - 1e-12) & (abs_w >= 45.0),
            "high",
            np.where((cov_ratio_raw >= 0.30 - 1e-12) & (abs_w >= 20.0), "medium", "low"),
        ),
    )

    return {
        "score": score,
        "raw_weighted": raw_weighted,
        "is_bullish": is_bullish,
        "stance": stance,
        "confidence": confidence,
        "coverage_ratio": cov_ratio,
        "available_weight": avail_w,
        "quarantined": quarantined,
        "trend_score": trend_score,
        "signed_volume_score": sv_score,
        "annual_high_proximity_score": ahp_score,
        "volatility_score": vol_score,
        "tie_breaker_used": tie_used,
    }


def _build_pit_market_view_decisions_for_dates(
    features: pd.DataFrame,
    mv_hist: dict[str, np.ndarray],
    target_dates_iso: set[str],
) -> dict[str, dict[str, dict[str, Any]]]:
    """Extract PIT strategy_decisions dicts ONLY for required ETF dates."""
    if features.empty or not target_dates_iso:
        return {}
    dates_str = features["date"].dt.strftime("%Y-%m-%d").to_numpy()
    mask = np.isin(dates_str, list(target_dates_iso))
    idxs = np.flatnonzero(mask)
    if idxs.size == 0:
        return {}
    sids = features["stock_id"].astype(str).to_numpy()
    stances = mv_hist["stance"]
    scores = mv_hist["score"]
    quarantined = mv_hist["quarantined"]
    out: dict[str, dict[str, dict[str, Any]]] = {}
    for i in idxs:
        d_iso = str(dates_str[i])
        out.setdefault(d_iso, {})[str(sids[i])] = {
            "market_view": {
                "stance": str(stances[i]),
                "score": float(scores[i]),
                "quality_status": "quarantined" if bool(quarantined[i]) else "usable",
            }
        }
    return out


# ---------------------------------------------------------------------------
# Strategy Lab Family / Variant & Market View Regression Evaluators
# ---------------------------------------------------------------------------


def _empty_skipped_counts() -> dict[str, int]:
    return {
        "limit_locked": 0,
        "exit_limit_down_locked": 0,
        "insufficient_future": 0,
        "discontinuity_quarantine": 0,
        "invalid_entry": 0,
    }


def _build_unavailable_strategy(
    strategy_id: str,
    horizons: Sequence[int],
    reason: str,
    *,
    pit_caveats: list[str] | None = None,
    has_cross_sectional: bool = False,
) -> dict[str, Any]:
    display_name, category, direction = STRATEGY_METADATA[strategy_id]
    cross_sec = (
        compute_cross_sectional_metrics(pd.DataFrame(), horizons=horizons)
        if has_cross_sectional
        else None
    )
    return {
        "strategy_id": strategy_id,
        "display_name": display_name,
        "category": category,
        "direction": direction,
        "status": "unavailable",
        "reason": reason,
        "data_window": {
            "first_date": None,
            "last_date": None,
            "evaluated_dates": 0,
            "signal_count": 0,
            "distinct_stocks": 0,
            "proxy_share_pct": 0.0,
            "pit_caveats": list(pit_caveats or []),
        },
        "skipped_counts": _empty_skipped_counts(),
        "horizons": {
            f"{h}d": _empty_horizon_metrics(direction, include_1d_decomp=(h == 1))
            for h in horizons
        },
        "managed_metrics": None,
        "cross_sectional": cross_sec,
        "portfolio_diagnostics": {
            "avg_daily_picks": 0.0,
            "max_daily_picks": 0,
            "turnover_pct": None,
            "distinct_stocks": 0,
        },
        "by_regime": {},
        "by_year": {},
        "positive_years": 0,
        "years_tested": 0,
        "sub_buckets": {},
    }


def _evaluate_market_view_strategy(
    features: pd.DataFrame,
    mv_hist: dict[str, np.ndarray],
    price_index: ForwardPriceIndex,
    *,
    eval_start_iso: str | None,
    eval_end_iso: str | None,
    horizons: Sequence[int],
    daily_bench_by_h: dict[int, dict[str, float]],
    use_adjusted: bool,
) -> dict[str, Any]:
    strategy_id = STRATEGY_LAB_MARKET_VIEW_ID
    display_name, category, direction = STRATEGY_METADATA[strategy_id]
    ahp_w = float(strategy_lab._MARKET_VIEW_WEIGHTS.get("annual_high_proximity", 0.0))
    vol_w = float(strategy_lab._MARKET_VIEW_WEIGHTS.get("volatility", 0.0))
    ohlcv_cov = ahp_w + vol_w
    caveats = [
        "theme_opportunity_overlay_excluded_current_context_only_no_historical_pit_series",
        (
            f"calibrated_ohlcv_factors_only:annual_high_proximity={ahp_w:.2f},"
            f"volatility={vol_w:.2f}(downside_semi_vol;max_ohlcv_coverage={ohlcv_cov:.2f};"
            f"calibration_id={strategy_lab.MARKET_VIEW_CALIBRATION_ID})"
        ),
    ]
    if use_adjusted:
        caveats.append("adjusted_prices_used_for_forward_returns_raw_ohlc_used_for_signals")
    if features.empty:
        return _build_unavailable_strategy(
            strategy_id, horizons, "no_kline_features", pit_caveats=caveats, has_cross_sectional=True
        )

    n_rows = len(features)
    sids_arr = features["stock_id"].astype(str).to_numpy()
    dates_str = features["date"].dt.strftime("%Y-%m-%d").to_numpy()
    years_arr = features["date"].dt.year.to_numpy(dtype=np.int32)
    regimes_arr = features["regime"].fillna("unknown").astype(str).to_numpy()

    in_window = np.ones(n_rows, dtype=bool)
    if eval_start_iso is not None:
        in_window &= dates_str >= eval_start_iso
    if eval_end_iso is not None:
        in_window &= dates_str <= eval_end_iso
    if not in_window.any():
        return _build_unavailable_strategy(
            strategy_id, horizons, "no_rows_in_evaluation_window", pit_caveats=caveats, has_cross_sectional=True
        )

    # Map dates to compact chronological integer codes for fast bincount aggregation
    unique_dates, date_codes = np.unique(dates_str, return_inverse=True)
    date_codes = date_codes.astype(np.int32)
    n_unique_dates = int(unique_dates.size)

    bench_code_arrays: dict[int, np.ndarray] = {}
    for h in horizons:
        bmap = daily_bench_by_h.get(h, {})
        b_arr = np.full(n_unique_dates, np.nan, dtype=np.float64)
        for code_i, d_s in enumerate(unique_dates):
            val = bmap.get(str(d_s))
            if val is not None and math.isfinite(val):
                b_arr[code_i] = float(val)
        bench_code_arrays[h] = b_arr

    # Build aligned evaluation OHLC arrays (adjusted if enabled & complete for stock, else raw)
    raw_o = pd.to_numeric(features["open"], errors="coerce").to_numpy(dtype=np.float64)
    raw_h = pd.to_numeric(features["high"], errors="coerce").to_numpy(dtype=np.float64)
    raw_l = pd.to_numeric(features["low"], errors="coerce").to_numpy(dtype=np.float64)
    raw_c = pd.to_numeric(features["close"], errors="coerce").to_numpy(dtype=np.float64)
    raw_v = pd.to_numeric(features["volume"], errors="coerce").to_numpy(dtype=np.float64)
    eval_o = raw_o.copy()
    eval_h = raw_h.copy()
    eval_l = raw_l.copy()
    eval_c = raw_c.copy()
    seg_id = pd.to_numeric(features["research_segment_id"], errors="coerce").fillna(0).to_numpy(dtype=np.int32)
    eval_disc = np.zeros(n_rows, dtype=bool)

    stock_changed = np.empty(n_rows, dtype=bool)
    stock_changed[0] = True
    if n_rows > 1:
        stock_changed[1:] = sids_arr[1:] != sids_arr[:-1]
    stock_starts = np.flatnonzero(stock_changed)
    stock_ends = np.append(stock_starts[1:], n_rows)

    if use_adjusted:
        for gs, ge in zip(stock_starts, stock_ends):
            sid = str(sids_arr[gs])
            ser = price_index.get(sid)
            if ser is not None and ser.adjusted_applied and len(ser.dates) == (ge - gs):
                eval_o[gs:ge] = ser.eval_opens
                eval_h[gs:ge] = ser.eval_highs
                eval_l[gs:ge] = ser.eval_lows
                eval_c[gs:ge] = ser.eval_closes
                seg_id[gs:ge] = ser.eval_segment_id
                eval_disc[gs:ge] = ser.eval_discontinuity

    stock_key = np.cumsum(stock_changed, dtype=np.int32)
    seg_changed = stock_changed.copy()
    if n_rows > 1:
        seg_changed[1:] |= seg_id[1:] != seg_id[:-1]
    seg_key = np.cumsum(seg_changed, dtype=np.int32)

    def _lead(arr: np.ndarray, periods: int, fill: Any = np.nan) -> np.ndarray:
        out = np.full(n_rows, fill, dtype=arr.dtype if not np.issubdtype(arr.dtype, np.integer) else np.float64)
        if periods <= 0 or periods >= n_rows:
            return out
        same = seg_key[:-periods] == seg_key[periods:]
        out[:-periods] = np.where(same, arr[periods:], fill)
        return out

    def _lead_code(arr: np.ndarray, periods: int) -> np.ndarray:
        out = np.full(n_rows, -1, dtype=np.int32)
        if periods <= 0 or periods >= n_rows:
            return out
        same = seg_key[:-periods] == seg_key[periods:]
        out[:-periods] = np.where(same, arr[periods:], -1)
        return out

    has_next_stock_bar = np.zeros(n_rows, dtype=bool)
    if n_rows > 1:
        has_next_stock_bar[:-1] = ~stock_changed[1:]

    same_seg_next = np.zeros(n_rows, dtype=bool)
    if n_rows > 1:
        same_seg_next[:-1] = seg_key[:-1] == seg_key[1:]

    next_raw_v = _lead(raw_v, 1)
    next_eval_o = _lead(eval_o, 1)
    next_eval_h = _lead(eval_h, 1)
    next_eval_l = _lead(eval_l, 1)

    quarantined = (mv_hist["quarantined"] | eval_disc) if use_adjusted else mv_hist["quarantined"]
    avail_w = mv_hist["available_weight"]
    is_bullish = mv_hist["is_bullish"]
    scores = mv_hist["score"]
    conf = mv_hist["confidence"]

    skipped = _empty_skipped_counts()
    skipped["discontinuity_quarantine"] = int((in_window & quarantined).sum())

    cand = in_window & (~quarantined) & (avail_w > 0.0)
    if not cand.any():
        tie_used = mv_hist.get("tie_breaker_used")
        if tie_used is not None:
            has_tie_signal = (tie_used != "non_positive_default") & (tie_used != "data_quality_fail_safe")
            cand = in_window & (~quarantined) & has_tie_signal
            if cand.any():
                caveats.append("single_stock_or_short_window_tie_breaker_fallback")
    if not cand.any():
        return _build_unavailable_strategy(
            strategy_id, horizons, "no_scored_market_view_rows_in_window", pit_caveats=caveats, has_cross_sectional=True
        )

    no_next = cand & (~has_next_stock_bar)
    skipped["insufficient_future"] += int(no_next.sum())

    entry_disc = cand & has_next_stock_bar & (~same_seg_next)
    skipped["discontinuity_quarantine"] += int(entry_disc.sum())

    next_eval_o_r8 = _py_round_array(next_eval_o, 8)
    valid_entry_ohlcv = (
        np.isfinite(next_eval_o)
        & (next_eval_o > 0.0)
        & np.isfinite(next_eval_o_r8)
        & (next_eval_o_r8 > 0.0)
        & np.isfinite(next_raw_v)
        & (next_raw_v > 0.0)
    )
    bad_entry = cand & has_next_stock_bar & same_seg_next & (~valid_entry_ohlcv)
    skipped["invalid_entry"] += int(bad_entry.sum())

    with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
        eval_c_lim = eval_c * 1.095
        entry_ge_lim = np.where(
            np.isfinite(eval_c_lim),
            _py_round_array(next_eval_o, 8) >= eval_c_lim,
            (next_eval_o / eval_c) >= 1.095,
        )
        limit_up_open = (
            is_bullish
            & np.isfinite(next_eval_o)
            & np.isfinite(eval_c)
            & (eval_c > 0.0)
            & entry_ge_lim
            & (next_eval_h == next_eval_l)
        )
    entry_lim_locked = cand & has_next_stock_bar & same_seg_next & valid_entry_ohlcv & limit_up_open
    skipped["limit_locked"] += int(entry_lim_locked.sum())

    # Require at least one requested horizon to complete within the same segment
    # (prevents ghost all-NaN rows when horizons omits 1d or hits discontinuity before min(horizons)).
    min_h = min(horizons)
    has_stock_min_h = np.zeros(n_rows, dtype=bool)
    same_seg_min_h = np.zeros(n_rows, dtype=bool)
    if 0 < min_h < n_rows:
        has_stock_min_h[:-min_h] = stock_key[:-min_h] == stock_key[min_h:]
        same_seg_min_h[:-min_h] = seg_key[:-min_h] == seg_key[min_h:]
    can_any_h = np.zeros(n_rows, dtype=bool)
    for h in horizons:
        if 0 < h < n_rows:
            ex_c_h = _lead(eval_c, h)
            can_any_h |= np.isfinite(ex_c_h) & (ex_c_h > 0.0)

    entered_pre_h = cand & has_next_stock_bar & same_seg_next & valid_entry_ohlcv & (~limit_up_open)
    no_h_rows = entered_pre_h & (~can_any_h)
    skipped["insufficient_future"] += int((no_h_rows & (~has_stock_min_h)).sum())
    skipped["discontinuity_quarantine"] += int((no_h_rows & has_stock_min_h & (~same_seg_min_h)).sum())
    skipped["invalid_entry"] += int((no_h_rows & has_stock_min_h & same_seg_min_h).sum())

    entered = entered_pre_h & can_any_h
    entered_idx = np.flatnonzero(entered)

    # Exit limit-down lockout tracking per bar (long only, never drops trades!)
    prev_eval_c_bar = np.full(n_rows, np.nan, dtype=np.float64)
    if n_rows > 1:
        same_prev = seg_key[1:] == seg_key[:-1]
        prev_eval_c_bar[1:] = np.where(same_prev, eval_c[:-1], np.nan)
    with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
        bar_is_ld = (
            np.isfinite(prev_eval_c_bar)
            & (prev_eval_c_bar > 0.0)
            & np.isfinite(eval_o)
            & np.isfinite(eval_c)
            & (_py_round_array(eval_o, 8) <= prev_eval_c_bar * 0.905)
            & (_py_round_array(eval_c, 8) <= prev_eval_c_bar * 0.905)
            & (eval_h == eval_l)
        )

    slip = SLIPPAGE_BPS_PER_SIDE / 10000.0
    slip_factor = (1.0 - slip) / (1.0 + slip)
    net_by_h: dict[int, np.ndarray] = {}
    gross_by_h: dict[int, np.ndarray] = {}
    raw_by_h: dict[int, np.ndarray] = {}
    exit_code_by_h: dict[int, np.ndarray] = {}
    any_exit_ld = np.zeros(entered_idx.size, dtype=bool)
    any_horizon_disc = np.zeros(entered_idx.size, dtype=bool)
    ctc_1d_arr = np.full(entered_idx.size, np.nan, dtype=np.float64)
    gap_1d_arr = np.full(entered_idx.size, np.nan, dtype=np.float64)

    e_is_bull = is_bullish[entered_idx]
    e_entry_o = next_eval_o[entered_idx]
    e_sig_c = eval_c[entered_idx]
    e_date_codes = date_codes[entered_idx]
    e_scores = scores[entered_idx]
    e_conf = conf[entered_idx]
    e_regimes = regimes_arr[entered_idx]
    e_years = years_arr[entered_idx]

    for h in horizons:
        exit_eval_c = _lead(eval_c, h)[entered_idx]
        exit_codes_h = _lead_code(date_codes, h)[entered_idx]
        valid_h = np.isfinite(exit_eval_c) & (exit_eval_c > 0.0) & (exit_codes_h >= 0)
        if 0 < h < n_rows and entered_idx.size > 0:
            has_stock_h = np.zeros(n_rows, dtype=bool)
            has_stock_h[:-h] = stock_key[:-h] == stock_key[h:]
            same_seg_h = np.zeros(n_rows, dtype=bool)
            same_seg_h[:-h] = seg_key[:-h] == seg_key[h:]
            any_horizon_disc |= has_stock_h[entered_idx] & (~same_seg_h[entered_idx])
        with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
            ratio = np.where(valid_h, exit_eval_c / e_entry_o, np.nan)
            ratio_fin = np.isfinite(ratio)
            raw_ret = np.where(ratio_fin, (ratio - 1.0) * 100.0, np.nan)
            raw_ret = np.where(np.isfinite(raw_ret), raw_ret, np.nan)
            long_net = np.where(
                ratio_fin,
                (ratio * slip_factor - 1.0) * 100.0 - ROUND_TRIP_COST_PCT,
                np.nan,
            )
            long_net = np.where(np.isfinite(long_net), long_net, np.nan)
        gross_h = np.where(e_is_bull, raw_ret, -raw_ret)
        net_h = np.where(e_is_bull, long_net, -raw_ret)
        raw_by_h[h] = raw_ret
        gross_by_h[h] = gross_h
        net_by_h[h] = net_h
        exit_code_by_h[h] = np.where(valid_h, exit_codes_h, -1)

        bar_ld_h = (_lead(bar_is_ld.astype(np.float64), h, fill=0.0)[entered_idx] == 1.0) & valid_h & e_is_bull
        any_exit_ld |= bar_ld_h

        if h == 1:
            with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
                ctc_raw = np.where(valid_h & (e_sig_c > 0.0), (exit_eval_c / e_sig_c - 1.0) * 100.0, np.nan)
                ctc_raw = np.where(np.isfinite(ctc_raw), ctc_raw, np.nan)
                gap_raw = np.where(valid_h & (e_sig_c > 0.0), (e_entry_o / e_sig_c - 1.0) * 100.0, np.nan)
                gap_raw = np.where(np.isfinite(gap_raw), gap_raw, np.nan)
            ctc_1d_arr = np.where(e_is_bull, ctc_raw, -ctc_raw)
            gap_1d_arr = gap_raw

    skipped["discontinuity_quarantine"] += int(any_horizon_disc.sum())
    skipped["exit_limit_down_locked"] = int(any_exit_ld.sum())

    horizons_out: dict[str, dict[str, Any]] = {}
    for h in horizons:
        horizons_out[f"{h}d"] = _compute_horizon_metrics_from_codes(
            net_by_h[h],
            gross_by_h[h],
            exit_code_by_h[h],
            e_date_codes,
            e_is_bull,
            strategy_direction="directional",
            horizon_days=float(h),
            bench_by_code=bench_code_arrays.get(h),
            include_1d_decomp=(h == 1),
            close_to_close_pct=ctc_1d_arr if h == 1 else None,
            overnight_gap_pct=gap_1d_arr if h == 1 else None,
        )

    # Cross-sectional IC across all non-quarantined scored rows (including limit-up rows if they have valid forward returns!)
    ic_idx = np.flatnonzero(cand & has_next_stock_bar & same_seg_next & valid_entry_ohlcv & can_any_h)
    ic_raw_by_h: dict[int, np.ndarray] = {}
    ic_entry_o = next_eval_o[ic_idx]
    for h in horizons:
        ex_c = _lead(eval_c, h)[ic_idx]
        with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
            ic_ret = np.where(np.isfinite(ex_c) & (ex_c > 0.0), (ex_c / ic_entry_o - 1.0) * 100.0, np.nan)
            ic_raw_by_h[h] = np.where(np.isfinite(ic_ret), ic_ret, np.nan)
    cross_sec = _compute_cross_sectional_from_arrays(
        date_codes[ic_idx],
        scores[ic_idx],
        ic_raw_by_h,
        horizons,
        min_cross_section=5,
        score_orientation="bullish_higher_is_better",
    )

    # Sub-buckets: bullish, bearish, confidence:high/medium/low
    primary_h = 5 if 5 in horizons else horizons[0]
    sub_specs = (
        ("bullish", e_is_bull, "long"),
        ("bearish", ~e_is_bull, "avoid"),
        ("confidence:high", e_conf == "high", "directional"),
        ("confidence:medium", e_conf == "medium", "directional"),
        ("confidence:low", e_conf == "low", "directional"),
    )
    sub_buckets: dict[str, dict[str, Any]] = {}
    for b_name, b_mask, b_dir in sub_specs:
        b_horizons: dict[str, dict[str, Any]] = {}
        for h in horizons:
            b_horizons[f"{h}d"] = _compute_horizon_metrics_from_codes(
                net_by_h[h][b_mask],
                gross_by_h[h][b_mask],
                exit_code_by_h[h][b_mask],
                e_date_codes[b_mask],
                e_is_bull[b_mask],
                strategy_direction=b_dir,
                horizon_days=float(h),
                bench_by_code=bench_code_arrays.get(h),
                include_1d_decomp=(h == 1),
                close_to_close_pct=ctc_1d_arr[b_mask] if h == 1 else None,
                overnight_gap_pct=gap_1d_arr[b_mask] if h == 1 else None,
            )
        pm = b_horizons[f"{primary_h}d"]
        sub_buckets[b_name] = {
            "direction": b_dir,
            "sample_count": pm["sample_count"],
            "win_rate_pct": pm["win_rate_pct"],
            "avg_net_return_pct": pm["avg_net_return_pct"],
            "benchmark_return_pct": pm["benchmark_return_pct"],
            "excess_return_pct": pm["excess_return_pct"],
            "profit_factor": pm["profit_factor"],
            "daily_t_stat": pm["daily_t_stat"],
            "horizons": b_horizons,
        }

    # Portfolio diagnostics (columnar fast calculation on entered rows)
    e_sids = sids_arr[entered_idx]
    if entered_idx.size > 0:
        uniq_ed_codes, inv_ed = np.unique(e_date_codes, return_inverse=True)
        day_counts = np.bincount(inv_ed)
        avg_daily_picks = _clean_float(float(day_counts.mean()), 2) or 0.0
        max_daily_picks = int(day_counts.max())
        distinct_stocks = int(len(set(e_sids.tolist())))
        # Compute turnover across chronological active dates
        turnover_pct: float | None = None
        if uniq_ed_codes.size >= 2:
            ord_d = np.argsort(inv_ed, kind="mergesort")
            sorted_inv = inv_ed[ord_d]
            sorted_sids = e_sids[ord_d]
            cuts = np.flatnonzero(np.concatenate(([True], sorted_inv[1:] != sorted_inv[:-1], [True])))
            turns: list[float] = []
            prev_set = set(sorted_sids[cuts[0]:cuts[1]].tolist())
            for k in range(1, len(cuts) - 1):
                cur_set = set(sorted_sids[cuts[k]:cuts[k + 1]].tolist())
                denom = max(len(prev_set), len(cur_set))
                if denom > 0:
                    turns.append((1.0 - len(prev_set & cur_set) / float(denom)) * 100.0)
                prev_set = cur_set
            if turns:
                turnover_pct = _clean_float(float(np.mean(turns)), 2)
        portfolio_diag = {
            "avg_daily_picks": avg_daily_picks,
            "max_daily_picks": max_daily_picks,
            "turnover_pct": turnover_pct,
            "distinct_stocks": distinct_stocks,
        }
    else:
        portfolio_diag = {
            "avg_daily_picks": 0.0,
            "max_daily_picks": 0,
            "turnover_pct": None,
            "distinct_stocks": 0,
        }

    # Regime & year breakdown on primary horizon (5d or first available)
    breakdown_h = primary_h
    if horizons_out[f"{breakdown_h}d"]["sample_count"] == 0:
        for h in horizons:
            if horizons_out[f"{h}d"]["sample_count"] > 0:
                breakdown_h = h
                break

    by_regime: dict[str, dict[str, Any]] = {}
    for reg_name in sorted(set(e_regimes.tolist())):
        rmask = e_regimes == reg_name
        m = _compute_horizon_metrics_from_codes(
            net_by_h[breakdown_h][rmask],
            gross_by_h[breakdown_h][rmask],
            exit_code_by_h[breakdown_h][rmask],
            e_date_codes[rmask],
            e_is_bull[rmask],
            strategy_direction="directional",
            horizon_days=float(breakdown_h),
            bench_by_code=bench_code_arrays.get(breakdown_h),
        )
        if m["sample_count"] > 0:
            reg_key = str(reg_name)
            by_regime[reg_key] = {
                "regime": reg_key,
                "sample_count": m["sample_count"],
                "win_rate_pct": m["win_rate_pct"],
                "avg_net_return_pct": m["avg_net_return_pct"],
                "median_net_return_pct": m["median_net_return_pct"],
                "benchmark_return_pct": m["benchmark_return_pct"],
                "excess_return_pct": m["excess_return_pct"],
                "profit_factor": m["profit_factor"],
                "payoff_ratio": m["payoff_ratio"],
                "daily_t_stat": m["daily_t_stat"],
                "sleeve_max_drawdown_pct": m["sleeve_max_drawdown_pct"],
            }

    by_year: dict[str, dict[str, Any]] = {}
    positive_years = 0
    for y_val in sorted(set(e_years.tolist())):
        ymask = e_years == y_val
        r_y = net_by_h[breakdown_h][ymask]
        r_y_fin = r_y[np.isfinite(r_y)]
        if r_y_fin.size == 0:
            continue
        r_y_mean = _safe_array_mean(r_y_fin)
        if r_y_mean is not None and r_y_mean > 0.0:
            positive_years += 1
        m = _compute_horizon_metrics_from_codes(
            net_by_h[breakdown_h][ymask],
            gross_by_h[breakdown_h][ymask],
            exit_code_by_h[breakdown_h][ymask],
            e_date_codes[ymask],
            e_is_bull[ymask],
            strategy_direction="directional",
            horizon_days=float(breakdown_h),
            bench_by_code=bench_code_arrays.get(breakdown_h),
        )
        y_int = int(y_val)
        by_year[str(y_int)] = {
            "year": y_int,
            "sample_count": m["sample_count"],
            "win_rate_pct": m["win_rate_pct"],
            "avg_net_return_pct": m["avg_net_return_pct"],
            "median_net_return_pct": m["median_net_return_pct"],
            "benchmark_return_pct": m["benchmark_return_pct"],
            "excess_return_pct": m["excess_return_pct"],
            "profit_factor": m["profit_factor"],
            "daily_t_stat": m["daily_t_stat"],
            "sleeve_max_drawdown_pct": m["sleeve_max_drawdown_pct"],
        }

    eval_dates_unique = sorted(set(dates_str[cand].tolist()))
    max_samples = max((int(h_d["sample_count"]) for h_d in horizons_out.values()), default=0)
    status = "ready" if max_samples >= 30 else ("insufficient" if eval_dates_unique else "unavailable")

    return {
        "strategy_id": strategy_id,
        "display_name": display_name,
        "category": category,
        "direction": direction,
        "status": status,
        "reason": None if status == "ready" else "sample_count_below_30",
        "data_window": {
            "first_date": eval_dates_unique[0] if eval_dates_unique else None,
            "last_date": eval_dates_unique[-1] if eval_dates_unique else None,
            "evaluated_dates": len(eval_dates_unique),
            "signal_count": int(entered_idx.size),
            "distinct_stocks": portfolio_diag["distinct_stocks"],
            "proxy_share_pct": 0.0,
            "pit_caveats": caveats,
        },
        "skipped_counts": skipped,
        "horizons": horizons_out,
        "managed_metrics": None,
        "cross_sectional": cross_sec,
        "portfolio_diagnostics": portfolio_diag,
        "by_regime": by_regime,
        "by_year": by_year,
        "positive_years": positive_years,
        "years_tested": len(by_year),
        "sub_buckets": sub_buckets,
    }


def _lookup_per_row_benchmarks(
    signal_dates: Sequence[Any] | np.ndarray,
    primary_horizons: Sequence[Any] | np.ndarray | None,
    daily_bench_by_h: dict[int, dict[str, float]],
    *,
    fallback_horizon: int = 10,
) -> np.ndarray:
    """Resolve date-matched benchmark return per trade row using each row's primary_horizon."""
    n = len(signal_dates)
    out = np.full(n, np.nan, dtype=np.float64)
    if not daily_bench_by_h or n == 0:
        return out
    for i in range(n):
        sd_iso = _canonical_date_str(signal_dates[i])
        if sd_iso is None:
            continue
        h_val = fallback_horizon
        if primary_horizons is not None:
            raw_h = primary_horizons[i]
            if raw_h is not None and not (isinstance(raw_h, float) and not math.isfinite(raw_h)):
                try:
                    h_int = int(raw_h)
                    if h_int > 0:
                        h_val = h_int
                except (TypeError, ValueError):
                    pass
        bmap = daily_bench_by_h.get(h_val)
        if not bmap:
            continue
        b_val = bmap.get(sd_iso)
        if b_val is not None and math.isfinite(b_val):
            out[i] = float(b_val)
    return out


def _summarize_variant_dataframe(
    df: pd.DataFrame,
    direction: str,
    horizons: Sequence[int],
    daily_bench_by_h: dict[int, dict[str, float]],
    *,
    include_managed: bool = True,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any] | None]:
    horizons_out: dict[str, dict[str, Any]] = {}
    if df.empty:
        for h in horizons:
            horizons_out[f"{h}d"] = _empty_horizon_metrics(direction, include_1d_decomp=(h == 1))
        managed = (
            {
                **_empty_horizon_metrics(direction, include_1d_decomp=False),
                "avg_holding_days": None,
                "avg_mfe_pct": None,
                "avg_mae_pct": None,
                "exit_breakdown": [],
            }
            if include_managed
            else None
        )
        return horizons_out, managed

    sig_dates = df["signal_date"].to_numpy(dtype=object)
    dirs = df["direction"].to_numpy(dtype=object)
    for h in horizons:
        horizons_out[f"{h}d"] = compute_horizon_metrics(
            df[f"return_{h}d_pct"].to_numpy(dtype=np.float64),
            df[f"gross_return_{h}d_pct"].to_numpy(dtype=np.float64),
            df[f"exit_date_{h}d"].to_numpy(dtype=object),
            sig_dates,
            trade_directions=dirs,
            strategy_direction=direction,
            horizon_days=float(h),
            benchmark_by_date=daily_bench_by_h.get(h),
            include_1d_decomp=(h == 1),
            close_to_close_pct=df["ctc_1d_pct"].to_numpy(dtype=np.float64) if h == 1 else None,
            overnight_gap_pct=df["gap_1d_pct"].to_numpy(dtype=np.float64) if h == 1 else None,
        )

    if not include_managed:
        return horizons_out, None

    ret_m = df["return_pct"].to_numpy(dtype=np.float64)
    valid_m = np.isfinite(ret_m)
    primary_h_col = (
        df["primary_horizon"].to_numpy(dtype=object) if "primary_horizon" in df.columns else None
    )
    if primary_h_col is not None:
        ph_num = pd.to_numeric(df["primary_horizon"], errors="coerce").to_numpy(dtype=np.float64)
        ph_fin = ph_num[valid_m & np.isfinite(ph_num) & (ph_num > 0.0)]
        ph_mean = _safe_array_mean(ph_fin)
        horizon_days_fallback = max(1.0, ph_mean) if ph_mean is not None else 10.0
    else:
        horizon_days_fallback = 10.0
    bench_vals = _lookup_per_row_benchmarks(
        sig_dates, primary_h_col, daily_bench_by_h, fallback_horizon=10
    )
    hb_arr = df["holding_bars"].to_numpy(dtype=np.float64)
    m_base = compute_horizon_metrics(
        ret_m,
        df["gross_return_pct"].to_numpy(dtype=np.float64),
        df["exit_date"].to_numpy(dtype=object),
        sig_dates,
        trade_directions=dirs,
        strategy_direction=direction,
        horizon_days=horizon_days_fallback,
        benchmark_values=bench_vals,
        holding_bars=hb_arr,
    )
    hb_fin = hb_arr[valid_m]
    hb_fin = hb_fin[np.isfinite(hb_fin) & (hb_fin > 0.0)]
    mfe_fin = df["mfe_pct"].to_numpy(dtype=np.float64)[valid_m]
    mfe_fin = mfe_fin[np.isfinite(mfe_fin)]
    mae_fin = df["mae_pct"].to_numpy(dtype=np.float64)[valid_m]
    mae_fin = mae_fin[np.isfinite(mae_fin)]

    managed_out = {
        **m_base,
        "avg_holding_days": _clean_float(_safe_array_mean(hb_fin), 2),
        "avg_mfe_pct": _clean_float(_safe_array_mean(mfe_fin), 3),
        "avg_mae_pct": _clean_float(_safe_array_mean(mae_fin), 3),
        "exit_breakdown": strategy_lab._exit_breakdown(df),
    }
    return horizons_out, managed_out


def _evaluate_strategy_lab_families(
    features: pd.DataFrame,
    price_index: ForwardPriceIndex,
    *,
    requested_families: list[str],
    eval_start_iso: str | None,
    eval_end_iso: str | None,
    horizons: Sequence[int],
    daily_bench_by_h: dict[int, dict[str, float]],
    use_adjusted: bool,
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Evaluate requested Strategy Lab families and all their predeclared variants."""
    if not requested_families:
        return {}, []

    family_set = set(requested_families)
    defs_by_family: dict[str, list[strategy_lab.StrategyDefinition]] = {}
    for defn in strategy_lab.STRATEGIES:
        if defn.family in family_set:
            defs_by_family.setdefault(defn.family, []).append(defn)

    if features.empty:
        out_strats: dict[str, dict[str, Any]] = {}
        variants_list: list[dict[str, Any]] = []
        for fam in requested_families:
            cid = f"strategy_lab:{fam}"
            out_strats[cid] = _build_unavailable_strategy(cid, horizons, "no_kline_features")
            for defn in defs_by_family.get(fam, []):
                variants_list.append(
                    {
                        "strategy_id": defn.id,
                        "variant_id": defn.id,
                        "family": defn.family,
                        "label": defn.label,
                        "direction": defn.direction,
                        "optimized": defn.optimized,
                        "primary_horizon_days": defn.primary_horizon,
                        "exit_policy": defn.exit_policy,
                        "stop_pct": defn.stop_pct,
                        "target_pct": defn.target_pct,
                        "cooldown_days": defn.cooldown_days,
                        "status": "unavailable",
                        "skipped_counts": _empty_skipped_counts(),
                        "horizons": {
                            f"{h}d": _empty_horizon_metrics(defn.direction, include_1d_decomp=(h == 1))
                            for h in horizons
                        },
                        "managed_metrics": None,
                        "portfolio_diagnostics": {
                            "avg_daily_picks": 0.0,
                            "max_daily_picks": 0,
                            "turnover_pct": None,
                            "distinct_stocks": 0,
                        },
                        "by_regime": {},
                        "by_year": {},
                        "positive_years": 0,
                        "years_tested": 0,
                    }
                )
        return out_strats, variants_list

    masks = strategy_lab.strategy_masks(features)
    n_rows = len(features)
    sids_arr = features["stock_id"].astype(str).to_numpy()
    dates_str = features["date"].dt.strftime("%Y-%m-%d").to_numpy()
    years_arr = features["date"].dt.year.to_numpy(dtype=np.int32)
    regimes_arr = features["regime"].fillna("unknown").astype(str).to_numpy()
    raw_o = pd.to_numeric(features["open"], errors="coerce").to_numpy(dtype=np.float64)
    raw_h = pd.to_numeric(features["high"], errors="coerce").to_numpy(dtype=np.float64)
    raw_l = pd.to_numeric(features["low"], errors="coerce").to_numpy(dtype=np.float64)
    raw_c = pd.to_numeric(features["close"], errors="coerce").to_numpy(dtype=np.float64)
    raw_v = pd.to_numeric(features["volume"], errors="coerce").to_numpy(dtype=np.float64)
    disc_arr = features["research_discontinuity"].fillna(False).to_numpy(dtype=bool)
    seg_arr = pd.to_numeric(features["research_segment_id"], errors="coerce").fillna(0).to_numpy(dtype=np.int32)

    stock_changed = np.empty(n_rows, dtype=bool)
    stock_changed[0] = True
    if n_rows > 1:
        stock_changed[1:] = sids_arr[1:] != sids_arr[:-1]
    stock_starts = np.flatnonzero(stock_changed)
    stock_ends = np.append(stock_starts[1:], n_rows)

    eval_o = raw_o.copy()
    eval_h = raw_h.copy()
    eval_l = raw_l.copy()
    eval_c = raw_c.copy()
    eval_seg = seg_arr.copy()
    eval_disc = disc_arr.copy()
    if use_adjusted:
        for gs, ge in zip(stock_starts, stock_ends):
            sid = str(sids_arr[gs])
            ser = price_index.get(sid)
            if ser is not None and ser.adjusted_applied and len(ser.dates) == (ge - gs):
                eval_o[gs:ge] = ser.eval_opens
                eval_h[gs:ge] = ser.eval_highs
                eval_l[gs:ge] = ser.eval_lows
                eval_c[gs:ge] = ser.eval_closes
                eval_seg[gs:ge] = ser.eval_segment_id
                eval_disc[gs:ge] = ser.eval_discontinuity

    in_window = np.ones(n_rows, dtype=bool)
    if eval_start_iso is not None:
        in_window &= dates_str >= eval_start_iso
    if eval_end_iso is not None:
        in_window &= dates_str <= eval_end_iso

    window_dates_sorted = sorted(set(dates_str[in_window].tolist()))
    min_h = min(horizons)

    # Pre-extract per-stock Python lists once for _managed_exit_arrays_core
    stock_slices: list[tuple[str, int, int, list[float], list[float], list[float], list[float], list[str]]] = []
    for gs, ge in zip(stock_starts, stock_ends):
        stock_slices.append(
            (
                str(sids_arr[gs]),
                int(gs),
                int(ge),
                eval_o[gs:ge].tolist(),
                eval_h[gs:ge].tolist(),
                eval_l[gs:ge].tolist(),
                eval_c[gs:ge].tolist(),
                dates_str[gs:ge].tolist(),
            )
        )

    variant_dfs: dict[str, pd.DataFrame] = {}
    variant_skips: dict[str, dict[str, int]] = {}
    variant_skips_by_year: dict[str, dict[int, dict[str, int]]] = {}
    variant_summaries: list[dict[str, Any]] = []
    variant_summary_map: dict[str, dict[str, Any]] = {}

    for defn in strategy_lab.STRATEGIES:
        if defn.family not in family_set:
            continue
        mask_arr = masks[defn.id].fillna(False).to_numpy(dtype=bool)
        is_long = defn.direction == "long"
        is_avoid = defn.direction == "avoid"
        skipped = _empty_skipped_counts()
        skips_yr: dict[int, dict[str, int]] = {}

        def _inc_skip(key: str, yr_val: int) -> None:
            skipped[key] += 1
            skips_yr.setdefault(yr_val, _empty_skipped_counts())[key] += 1

        records: list[dict[str, Any]] = []
        for sid, gs, ge, g_eo, g_eh, g_el, g_ec, g_dates in stock_slices:
            g_len = ge - gs
            local_signals = np.flatnonzero(mask_arr[gs:ge])
            if local_signals.size == 0:
                continue
            g_ro = raw_o[gs:ge]
            g_rh = raw_h[gs:ge]
            g_rl = raw_l[gs:ge]
            g_rc = raw_c[gs:ge]
            g_rv = raw_v[gs:ge]
            g_disc = disc_arr[gs:ge]
            g_eval_disc = eval_disc[gs:ge]
            g_seg = eval_seg[gs:ge]
            g_in_win = in_window[gs:ge]
            g_years = years_arr[gs:ge]
            g_regimes = regimes_arr[gs:ge]

            last_entered = -10_000
            for sig_i in local_signals:
                sig_idx = int(sig_i)
                if sig_idx - last_entered <= defn.cooldown_days:
                    continue
                in_w = bool(g_in_win[sig_idx])
                yr_i = int(g_years[sig_idx])
                entry_idx = sig_idx + 1
                if entry_idx >= g_len:
                    if in_w:
                        _inc_skip("insufficient_future", yr_i)
                    continue
                if g_disc[sig_idx] or g_eval_disc[sig_idx] or g_seg[entry_idx] != g_seg[sig_idx]:
                    if in_w:
                        _inc_skip("discontinuity_quarantine", yr_i)
                    continue
                entry_open = g_eo[entry_idx]
                if (
                    not math.isfinite(entry_open)
                    or entry_open <= 0.0
                    or round(entry_open, 8) <= 0.0
                    or g_rv[entry_idx] <= 0.0
                ):
                    if in_w:
                        _inc_skip("invalid_entry", yr_i)
                    continue
                if is_long and _is_entry_limit_up_locked(
                    float(g_eo[entry_idx]),
                    float(g_eh[entry_idx]),
                    float(g_el[entry_idx]),
                    float(g_ec[sig_idx]),
                ):
                    if in_w:
                        _inc_skip("limit_locked", yr_i)
                    continue

                # Ensure at least one requested horizon can complete
                can_any_h = any(
                    (sig_idx + h < g_len) and (g_seg[sig_idx + h] == g_seg[sig_idx])
                    for h in horizons
                )
                if not can_any_h:
                    if in_w:
                        if sig_idx + min_h >= g_len:
                            _inc_skip("insufficient_future", yr_i)
                        else:
                            _inc_skip("discontinuity_quarantine", yr_i)
                    continue

                # Consume cooldown across full timeline (including warmup!)
                last_entered = sig_idx
                if not in_w:
                    continue

                rec: dict[str, Any] = {
                    "strategy_id": defn.id,
                    "family": defn.family,
                    "direction": defn.direction,
                    "primary_horizon": defn.primary_horizon,
                    "stock_id": sid,
                    "signal_date": g_dates[sig_idx],
                    "entry_date": g_dates[entry_idx],
                    "year": yr_i,
                    "regime": str(g_regimes[sig_idx]),
                }
                had_disc = False
                hit_exit_ld = False
                for h in horizons:
                    h_idx = sig_idx + h
                    if h_idx >= g_len:
                        rec[f"gross_return_{h}d_pct"] = math.nan
                        rec[f"return_{h}d_pct"] = math.nan
                        rec[f"exit_date_{h}d"] = None
                        if h == 1:
                            rec["ctc_1d_pct"] = math.nan
                            rec["gap_1d_pct"] = math.nan
                        continue
                    if g_seg[h_idx] != g_seg[sig_idx]:
                        had_disc = True
                        rec[f"gross_return_{h}d_pct"] = math.nan
                        rec[f"return_{h}d_pct"] = math.nan
                        rec[f"exit_date_{h}d"] = None
                        if h == 1:
                            rec["ctc_1d_pct"] = math.nan
                            rec["gap_1d_pct"] = math.nan
                        continue
                    ex_c = g_ec[h_idx]
                    raw_g = (ex_c / entry_open - 1.0) * 100.0
                    if is_avoid:
                        rec[f"gross_return_{h}d_pct"] = -raw_g
                        rec[f"return_{h}d_pct"] = -raw_g
                    else:
                        rec[f"gross_return_{h}d_pct"] = raw_g
                        rec[f"return_{h}d_pct"] = strategy_lab._net_long_return(entry_open, ex_c)
                    rec[f"exit_date_{h}d"] = g_dates[h_idx]

                    if is_long and h_idx >= 1 and g_seg[h_idx] == g_seg[h_idx - 1]:
                        if _is_exit_limit_down_locked(
                            float(g_eo[h_idx]),
                            float(g_eh[h_idx]),
                            float(g_el[h_idx]),
                            float(g_ec[h_idx]),
                            float(g_ec[h_idx - 1]),
                        ):
                            hit_exit_ld = True

                    if h == 1:
                        sig_c = g_ec[sig_idx]
                        ctc_raw = (ex_c / sig_c - 1.0) * 100.0
                        gap_raw = (entry_open / sig_c - 1.0) * 100.0
                        rec["ctc_1d_pct"] = -ctc_raw if is_avoid else ctc_raw
                        rec["gap_1d_pct"] = gap_raw

                # Managed exit outcome
                prim_end = sig_idx + defn.primary_horizon + 1
                if prim_end > g_len:
                    rec["gross_return_pct"] = math.nan
                    rec["return_pct"] = math.nan
                    rec["exit_date"] = None
                    rec["exit_reason"] = None
                    rec["holding_bars"] = math.nan
                    rec["mfe_pct"] = math.nan
                    rec["mae_pct"] = math.nan
                elif g_seg[prim_end - 1] != g_seg[sig_idx]:
                    had_disc = True
                    rec["gross_return_pct"] = math.nan
                    rec["return_pct"] = math.nan
                    rec["exit_date"] = None
                    rec["exit_reason"] = None
                    rec["holding_bars"] = math.nan
                    rec["mfe_pct"] = math.nan
                    rec["mae_pct"] = math.nan
                elif is_avoid:
                    ex_c = g_ec[prim_end - 1]
                    fwd = (ex_c / entry_open - 1.0) * 100.0
                    win_hi = max(g_eh[entry_idx:prim_end])
                    win_lo = min(g_el[entry_idx:prim_end])
                    rec["gross_return_pct"] = -fwd
                    rec["return_pct"] = -fwd
                    rec["exit_date"] = g_dates[prim_end - 1]
                    rec["exit_reason"] = "avoidance_horizon"
                    rec["holding_bars"] = float(defn.primary_horizon)
                    rec["mfe_pct"] = (1.0 - win_lo / entry_open) * 100.0
                    rec["mae_pct"] = (1.0 - win_hi / entry_open) * 100.0
                else:
                    ex_px, ex_date, ex_reason, mfe, mae, hold_bars = strategy_lab._managed_exit_arrays_core(
                        g_eo, g_eh, g_el, g_ec, g_dates, entry_idx, prim_end, entry_open, defn
                    )
                    rec["gross_return_pct"] = (ex_px / entry_open - 1.0) * 100.0
                    rec["return_pct"] = strategy_lab._net_long_return(entry_open, ex_px)
                    rec["exit_date"] = ex_date
                    rec["exit_reason"] = ex_reason
                    rec["holding_bars"] = float(hold_bars)
                    rec["mfe_pct"] = float(mfe)
                    rec["mae_pct"] = float(mae)
                    m_exit_idx = entry_idx + hold_bars - 1
                    if m_exit_idx >= 1 and g_seg[m_exit_idx] == g_seg[m_exit_idx - 1]:
                        if _is_exit_limit_down_locked(
                            float(g_eo[m_exit_idx]),
                            float(g_eh[m_exit_idx]),
                            float(g_el[m_exit_idx]),
                            float(g_ec[m_exit_idx]),
                            float(g_ec[m_exit_idx - 1]),
                        ):
                            hit_exit_ld = True

                if had_disc:
                    _inc_skip("discontinuity_quarantine", yr_i)
                if hit_exit_ld:
                    _inc_skip("exit_limit_down_locked", yr_i)

                records.append(rec)

        v_df = pd.DataFrame(records)
        variant_dfs[defn.id] = v_df
        variant_skips[defn.id] = skipped
        variant_skips_by_year[defn.id] = skips_yr

        v_horizons, v_managed = _summarize_variant_dataframe(
            v_df, defn.direction, horizons, daily_bench_by_h, include_managed=True
        )
        v_pdiag = (
            compute_portfolio_diagnostics(v_df["signal_date"].tolist(), v_df["stock_id"].tolist())
            if not v_df.empty
            else {"avg_daily_picks": 0.0, "max_daily_picks": 0, "turnover_pct": None, "distinct_stocks": 0}
        )
        if not v_df.empty:
            v_by_reg, v_by_yr, v_pos_yr, v_yr_cnt = _summarize_regime_and_year(
                net_returns=v_df["return_pct"].to_numpy(dtype=np.float64),
                gross_returns=v_df["gross_return_pct"].to_numpy(dtype=np.float64),
                exit_dates=v_df["exit_date"].to_numpy(dtype=object),
                signal_dates=v_df["signal_date"].to_numpy(dtype=object),
                trade_directions=v_df["direction"].to_numpy(dtype=object),
                regimes=v_df["regime"].to_numpy(dtype=object),
                years=v_df["year"].to_numpy(dtype=np.float64),
                strategy_direction=defn.direction,
                horizon_days=float(defn.primary_horizon),
                benchmark_by_date=daily_bench_by_h.get(defn.primary_horizon),
                holding_bars=v_df["holding_bars"].to_numpy(dtype=np.float64),
            )
        else:
            v_by_reg, v_by_yr, v_pos_yr, v_yr_cnt = {}, {}, 0, 0

        v_max_n = max(
            [int(h_d["sample_count"]) for h_d in v_horizons.values()]
            + [int(v_managed["sample_count"]) if v_managed else 0]
        )
        v_status = "ready" if v_max_n >= 30 else ("insufficient" if window_dates_sorted else "unavailable")
        v_entry = {
            "strategy_id": defn.id,
            "variant_id": defn.id,
            "family": defn.family,
            "label": defn.label,
            "direction": defn.direction,
            "optimized": defn.optimized,
            "primary_horizon_days": defn.primary_horizon,
            "exit_policy": defn.exit_policy,
            "stop_pct": defn.stop_pct,
            "target_pct": defn.target_pct,
            "cooldown_days": defn.cooldown_days,
            "status": v_status,
            "data_window": {
                "first_date": window_dates_sorted[0] if window_dates_sorted else None,
                "last_date": window_dates_sorted[-1] if window_dates_sorted else None,
                "evaluated_dates": len(window_dates_sorted),
                "signal_count": int(len(v_df)),
                "distinct_stocks": v_pdiag["distinct_stocks"],
                "proxy_share_pct": 0.0,
                "pit_caveats": (
                    ["adjusted_prices_used_for_forward_returns_raw_ohlc_used_for_signals"]
                    if use_adjusted
                    else []
                ),
            },
            "skipped_counts": skipped,
            "horizons": v_horizons,
            "managed_metrics": v_managed,
            "portfolio_diagnostics": v_pdiag,
            "by_regime": v_by_reg,
            "by_year": v_by_yr,
            "positive_years": v_pos_yr,
            "years_tested": v_yr_cnt,
        }
        variant_summaries.append(v_entry)
        variant_summary_map[defn.id] = v_entry

    # Aggregate each Strategy Lab family via walk-forward OOS selection (or unoptimized _base fallback)
    family_outputs: dict[str, dict[str, Any]] = {}
    for fam in requested_families:
        cid = f"strategy_lab:{fam}"
        display_name, category, direction = STRATEGY_METADATA[cid]
        fam_defs = defs_by_family.get(fam, [])
        non_empty_parts = [variant_dfs[d.id] for d in fam_defs if not variant_dfs[d.id].empty]
        fam_all_df = pd.concat(non_empty_parts, ignore_index=True) if non_empty_parts else pd.DataFrame()
        base_def = next((d for d in fam_defs if not d.optimized), fam_defs[0])

        wf_res = strategy_lab.walk_forward_family(
            fam_all_df, fam, family_trades_override=fam_all_df
        )
        selections = wf_res.get("selections") or []

        # Reconstruct exact selected OOS trade frame matching walk_forward_family
        oos_parts: list[pd.DataFrame] = []
        agg_skips = _empty_skipped_counts()
        for sel in selections:
            sel_id = sel.get("selected_strategy_id")
            t_yr = sel.get("test_year")
            if sel_id and t_yr is not None and sel_id in variant_dfs:
                vdf = variant_dfs[sel_id]
                if not vdf.empty:
                    sub = vdf[vdf["year"] == int(t_yr)]
                    if not sub.empty:
                        oos_parts.append(sub)
                yr_sk = variant_skips_by_year.get(sel_id, {}).get(int(t_yr), {})
                for k_sk in agg_skips:
                    agg_skips[k_sk] += int(yr_sk.get(k_sk, 0))

        caveats: list[str] = []
        if direction == "avoid":
            caveats.append("avoidance_metric_zero_short_costs")
        if use_adjusted:
            caveats.append("adjusted_prices_used_for_forward_returns_raw_ohlc_used_for_signals")

        if oos_parts:
            fam_eval_df = pd.concat(oos_parts, ignore_index=True)
            selection_mode = "walk_forward_oos"
            fam_skips = agg_skips
        else:
            fam_eval_df = variant_dfs[base_def.id]
            selection_mode = "base_variant_fallback"
            fam_skips = dict(variant_skips[base_def.id])
            caveats.append("walk_forward_selection_unavailable_used_unoptimized_base_variant")

        fam_horizons, fam_managed = _summarize_variant_dataframe(
            fam_eval_df, direction, horizons, daily_bench_by_h, include_managed=True
        )
        if fam_managed is not None:
            fam_managed["selection_mode"] = selection_mode
            fam_managed["selections"] = selections
            fam_managed["robustness"] = strategy_lab._walk_forward_robustness(fam_eval_df, direction)

        fam_pdiag = (
            compute_portfolio_diagnostics(fam_eval_df["signal_date"].tolist(), fam_eval_df["stock_id"].tolist())
            if not fam_eval_df.empty
            else {"avg_daily_picks": 0.0, "max_daily_picks": 0, "turnover_pct": None, "distinct_stocks": 0}
        )

        # Breakdown on managed returns if available, else primary horizon
        if not fam_eval_df.empty and np.isfinite(fam_eval_df["return_pct"].to_numpy(dtype=np.float64)).any():
            fam_ph_col = (
                fam_eval_df["primary_horizon"].to_numpy(dtype=object)
                if "primary_horizon" in fam_eval_df.columns
                else None
            )
            fam_ph_num = (
                pd.to_numeric(fam_eval_df["primary_horizon"], errors="coerce").to_numpy(dtype=np.float64)
                if "primary_horizon" in fam_eval_df.columns
                else None
            )
            fam_bench_vals = _lookup_per_row_benchmarks(
                fam_eval_df["signal_date"].to_numpy(dtype=object),
                fam_ph_col,
                daily_bench_by_h,
                fallback_horizon=int(base_def.primary_horizon),
            )
            fam_by_reg, fam_by_yr, fam_pos_yr, fam_yr_cnt = _summarize_regime_and_year(
                net_returns=fam_eval_df["return_pct"].to_numpy(dtype=np.float64),
                gross_returns=fam_eval_df["gross_return_pct"].to_numpy(dtype=np.float64),
                exit_dates=fam_eval_df["exit_date"].to_numpy(dtype=object),
                signal_dates=fam_eval_df["signal_date"].to_numpy(dtype=object),
                trade_directions=fam_eval_df["direction"].to_numpy(dtype=object),
                regimes=fam_eval_df["regime"].to_numpy(dtype=object),
                years=fam_eval_df["year"].to_numpy(dtype=np.float64),
                strategy_direction=direction,
                horizon_days=float(base_def.primary_horizon),
                benchmark_values=fam_bench_vals,
                holding_bars=fam_eval_df["holding_bars"].to_numpy(dtype=np.float64),
                horizon_days_col=fam_ph_num,
            )
        elif not fam_eval_df.empty:
            fb_h = next((h for h in horizons if fam_horizons[f"{h}d"]["sample_count"] > 0), horizons[0])
            fam_by_reg, fam_by_yr, fam_pos_yr, fam_yr_cnt = _summarize_regime_and_year(
                net_returns=fam_eval_df[f"return_{fb_h}d_pct"].to_numpy(dtype=np.float64),
                gross_returns=fam_eval_df[f"gross_return_{fb_h}d_pct"].to_numpy(dtype=np.float64),
                exit_dates=fam_eval_df[f"exit_date_{fb_h}d"].to_numpy(dtype=object),
                signal_dates=fam_eval_df["signal_date"].to_numpy(dtype=object),
                trade_directions=fam_eval_df["direction"].to_numpy(dtype=object),
                regimes=fam_eval_df["regime"].to_numpy(dtype=object),
                years=fam_eval_df["year"].to_numpy(dtype=np.float64),
                strategy_direction=direction,
                horizon_days=float(fb_h),
                benchmark_by_date=daily_bench_by_h.get(fb_h),
            )
        else:
            fam_by_reg, fam_by_yr, fam_pos_yr, fam_yr_cnt = {}, {}, 0, 0

        sub_buckets: dict[str, dict[str, Any]] = {}
        for d in fam_defs:
            vs = variant_summary_map[d.id]
            vm = vs["managed_metrics"] or {}
            sub_buckets[d.id] = {
                "direction": d.direction,
                "optimized": d.optimized,
                "sample_count": vm.get("sample_count", 0),
                "win_rate_pct": vm.get("win_rate_pct"),
                "avg_net_return_pct": vm.get("avg_net_return_pct"),
                "benchmark_return_pct": vm.get("benchmark_return_pct"),
                "excess_return_pct": vm.get("excess_return_pct"),
                "profit_factor": vm.get("profit_factor"),
                "daily_t_stat": vm.get("daily_t_stat"),
                "horizons": vs["horizons"],
            }

        max_n = max(
            [int(h_d["sample_count"]) for h_d in fam_horizons.values()]
            + [int(fam_managed["sample_count"]) if fam_managed else 0]
        )
        fam_status = "ready" if max_n >= 30 else ("insufficient" if window_dates_sorted else "unavailable")

        family_outputs[cid] = {
            "strategy_id": cid,
            "display_name": display_name,
            "category": category,
            "direction": direction,
            "status": fam_status,
            "reason": None if fam_status == "ready" else "sample_count_below_30",
            "data_window": {
                "first_date": window_dates_sorted[0] if window_dates_sorted else None,
                "last_date": window_dates_sorted[-1] if window_dates_sorted else None,
                "evaluated_dates": len(window_dates_sorted),
                "signal_count": int(len(fam_eval_df)),
                "distinct_stocks": fam_pdiag["distinct_stocks"],
                "proxy_share_pct": 0.0,
                "pit_caveats": caveats,
            },
            "skipped_counts": fam_skips,
            "horizons": fam_horizons,
            "managed_metrics": fam_managed,
            "cross_sectional": None,
            "portfolio_diagnostics": fam_pdiag,
            "by_regime": fam_by_reg,
            "by_year": fam_by_yr,
            "positive_years": fam_pos_yr,
            "years_tested": fam_yr_cnt,
            "sub_buckets": sub_buckets,
        }

    return family_outputs, variant_summaries


# ---------------------------------------------------------------------------
# Unified SignalRecord Outcome Evaluator for All 12 Non-Strategy-Lab Strategies
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SignalRecord:
    strategy_id: str
    stock_id: str
    signal_date: str
    direction: str  # "long" | "avoid"
    score: float | None = None
    bucket: str | None = None
    extra_buckets: tuple[str, ...] = ()
    is_proxy: bool = False
    include_in_primary: bool = True
    include_in_ic: bool = True


def _simulate_signal_outcome(
    sig: SignalRecord,
    price_index: ForwardPriceIndex,
    horizons: Sequence[int],
    regime_by_date: dict[str, str],
    *,
    use_adjusted: bool,
) -> tuple[dict[str, Any] | None, str | None, bool, bool, dict[str, float] | None]:
    """Evaluate one SignalRecord against ForwardPriceIndex.

    Returns (outcome_row_or_None, skip_reason_at_entry, had_horizon_discontinuity,
    hit_exit_limit_down, limit_locked_ic_raw_returns_or_None).
    """
    ser = price_index.get(sig.stock_id)
    if ser is None:
        return None, "invalid_entry", False, False, None
    sig_idx = ser.date_to_idx.get(sig.signal_date)
    if sig_idx is None:
        return None, "invalid_entry", False, False, None

    raw_o, raw_h, raw_l, raw_c, raw_v = ser.opens, ser.highs, ser.lows, ser.closes, ser.volumes
    adj_on = use_adjusted and ser.adjusted_applied
    eval_o = ser.eval_opens if adj_on else raw_o
    eval_h = ser.eval_highs if adj_on else raw_h
    eval_l = ser.eval_lows if adj_on else raw_l
    eval_c = ser.eval_closes if adj_on else raw_c
    disc = ser.eval_discontinuity if adj_on else ser.discontinuity
    seg = ser.eval_segment_id if adj_on else ser.segment_id

    if not math.isfinite(eval_c[sig_idx]) or eval_c[sig_idx] <= 0.0:
        return None, "invalid_entry", False, False, None

    n = len(ser.dates)
    entry_idx = sig_idx + 1
    if entry_idx >= n:
        return None, "insufficient_future", False, False, None
    if disc[sig_idx] or seg[entry_idx] != seg[sig_idx]:
        return None, "discontinuity_quarantine", False, False, None

    entry_open = float(eval_o[entry_idx])
    if (
        not math.isfinite(entry_open)
        or entry_open <= 0.0
        or round(entry_open, 8) <= 0.0
        or raw_v[entry_idx] <= 0.0
    ):
        return None, "invalid_entry", False, False, None

    is_long = sig.direction == "long"
    can_any_h = any(
        (sig_idx + h < n)
        and (seg[sig_idx + h] == seg[sig_idx])
        and math.isfinite(float(eval_c[sig_idx + h]))
        and float(eval_c[sig_idx + h]) > 0.0
        for h in horizons
    )
    if is_long and _is_entry_limit_up_locked(
        float(eval_o[entry_idx]),
        float(eval_h[entry_idx]),
        float(eval_l[entry_idx]),
        float(eval_c[sig_idx]),
    ):
        # Skip executable long trade, but still compute raw forward returns for symmetric
        # cross-sectional IC (matching strategy_lab:market_view) when >=1 horizon completes.
        if not can_any_h:
            return None, "limit_locked", False, False, None
        ic_raw: dict[str, float] = {}
        for h in horizons:
            exit_idx = sig_idx + h
            if exit_idx >= n or seg[exit_idx] != seg[sig_idx]:
                ic_raw[f"raw_return_{h}d_pct"] = math.nan
            else:
                exit_c = float(eval_c[exit_idx])
                ic_raw[f"raw_return_{h}d_pct"] = (
                    (exit_c / entry_open - 1.0) * 100.0
                    if math.isfinite(exit_c) and exit_c > 0.0
                    else math.nan
                )
        return None, "limit_locked", False, False, ic_raw

    if not can_any_h:
        min_h = min(horizons)
        if sig_idx + min_h >= n:
            return None, "insufficient_future", False, False, None
        if seg[sig_idx + min_h] != seg[sig_idx]:
            return None, "discontinuity_quarantine", False, False, None
        return None, "invalid_entry", False, False, None

    row: dict[str, Any] = {
        "stock_id": sig.stock_id,
        "signal_date": sig.signal_date,
        "direction": sig.direction,
        "score": sig.score,
        "year": int(sig.signal_date[:4]),
        "regime": regime_by_date.get(sig.signal_date, "unknown"),
    }
    had_disc = False
    hit_exit_ld = False
    sig_c = float(eval_c[sig_idx])
    for h in horizons:
        exit_idx = sig_idx + h
        if exit_idx >= n:
            row[f"raw_return_{h}d_pct"] = math.nan
            row[f"gross_return_{h}d_pct"] = math.nan
            row[f"return_{h}d_pct"] = math.nan
            row[f"exit_date_{h}d"] = None
            if h == 1:
                row["ctc_1d_pct"] = math.nan
                row["gap_1d_pct"] = math.nan
            continue
        if seg[exit_idx] != seg[sig_idx]:
            had_disc = True
            row[f"raw_return_{h}d_pct"] = math.nan
            row[f"gross_return_{h}d_pct"] = math.nan
            row[f"return_{h}d_pct"] = math.nan
            row[f"exit_date_{h}d"] = None
            if h == 1:
                row["ctc_1d_pct"] = math.nan
                row["gap_1d_pct"] = math.nan
            continue

        exit_c = float(eval_c[exit_idx])
        raw_ret = (exit_c / entry_open - 1.0) * 100.0
        row[f"raw_return_{h}d_pct"] = raw_ret
        if is_long:
            row[f"gross_return_{h}d_pct"] = raw_ret
            row[f"return_{h}d_pct"] = strategy_lab._net_long_return(entry_open, exit_c)
        else:
            row[f"gross_return_{h}d_pct"] = -raw_ret
            row[f"return_{h}d_pct"] = -raw_ret
        row[f"exit_date_{h}d"] = ser.dates[exit_idx]

        if is_long and exit_idx >= 1 and seg[exit_idx] == seg[exit_idx - 1]:
            if _is_exit_limit_down_locked(
                float(eval_o[exit_idx]),
                float(eval_h[exit_idx]),
                float(eval_l[exit_idx]),
                float(eval_c[exit_idx]),
                float(eval_c[exit_idx - 1]),
            ):
                hit_exit_ld = True

        if h == 1:
            ctc_raw = (exit_c / sig_c - 1.0) * 100.0
            gap_raw = (entry_open / sig_c - 1.0) * 100.0
            row["ctc_1d_pct"] = ctc_raw if is_long else -ctc_raw
            row["gap_1d_pct"] = gap_raw

    return row, None, had_disc, hit_exit_ld, None


def _evaluate_signal_records_strategy(
    strategy_id: str,
    records: list[SignalRecord],
    evaluated_dates: list[str],
    price_index: ForwardPriceIndex,
    *,
    horizons: Sequence[int],
    daily_bench_by_h: dict[int, dict[str, float]],
    regime_by_date: dict[str, str],
    pit_caveats: list[str],
    use_adjusted: bool,
    enable_cross_sectional: bool = True,
    sampling_stride: int = 1,
    total_window_dates: int | None = None,
) -> dict[str, Any]:
    display_name, category, strategy_direction = STRATEGY_METADATA[strategy_id]
    caveats = list(dict.fromkeys(pit_caveats))
    if use_adjusted:
        caveats.append("adjusted_prices_used_for_forward_returns_raw_ohlc_used_for_signals")
    if sampling_stride > 1:
        caveats.append(f"deterministic_stride_{sampling_stride}d_applied_for_compute_budget")

    if not evaluated_dates:
        return _build_unavailable_strategy(
            strategy_id,
            horizons,
            "no_active_evaluation_dates",
            pit_caveats=caveats,
            has_cross_sectional=enable_cross_sectional,
        )

    skipped = _empty_skipped_counts()
    primary_rows: list[dict[str, Any]] = []
    bucket_rows: dict[str, list[dict[str, Any]]] = {}
    bucket_dirs: dict[str, set[str]] = {}
    ic_rows: list[dict[str, Any]] = []

    seen_primary: set[tuple[str, str]] = set()
    seen_ic: set[tuple[str, str]] = set()
    seen_bucket: set[tuple[str, str, str]] = set()

    primary_proxy_cnt = 0
    primary_total_cnt = 0

    for sig in records:
        # Primary deduplication & skip accounting
        if sig.include_in_primary:
            pkey = (sig.signal_date, sig.stock_id)
            if pkey in seen_primary:
                continue
            seen_primary.add(pkey)
            primary_total_cnt += 1
            if sig.is_proxy:
                primary_proxy_cnt += 1

        row, skip_reason, had_disc, hit_exit_ld, limit_locked_ic_raw = _simulate_signal_outcome(
            sig, price_index, horizons, regime_by_date, use_adjusted=use_adjusted
        )

        # Cross-sectional IC panel: symmetric across directions for all non-quarantined
        # valid-entry scored signals (matching strategy_lab:market_view), while trade
        # execution strictly skips limit-up locked long opens.
        if (
            enable_cross_sectional
            and sig.include_in_ic
            and sig.score is not None
            and math.isfinite(sig.score)
        ):
            ic_src = row if row is not None else limit_locked_ic_raw
            if ic_src is not None:
                ikey = (sig.signal_date, sig.stock_id)
                if ikey not in seen_ic:
                    seen_ic.add(ikey)
                    ic_score = -float(sig.score) if strategy_direction == "avoid" else float(sig.score)
                    ic_entry: dict[str, Any] = {
                        "signal_date": sig.signal_date,
                        "stock_id": sig.stock_id,
                        "score": ic_score,
                    }
                    for h in horizons:
                        ic_entry[f"raw_return_{h}d_pct"] = ic_src[f"raw_return_{h}d_pct"]
                    ic_rows.append(ic_entry)

        if sig.include_in_primary:
            if skip_reason is not None:
                skipped[skip_reason] += 1
                continue
            if had_disc:
                skipped["discontinuity_quarantine"] += 1
            if hit_exit_ld:
                skipped["exit_limit_down_locked"] += 1
            assert row is not None
            primary_rows.append(row)

        if row is not None:
            # Sub-buckets
            b_names: list[str] = []
            if sig.bucket:
                b_names.append(sig.bucket)
            for eb in sig.extra_buckets:
                if eb and eb not in b_names:
                    b_names.append(eb)
            for b_name in b_names:
                bkey = (b_name, sig.signal_date, sig.stock_id)
                if bkey not in seen_bucket:
                    seen_bucket.add(bkey)
                    bucket_rows.setdefault(b_name, []).append(row)
                    bucket_dirs.setdefault(b_name, set()).add(sig.direction)

    primary_df = pd.DataFrame(primary_rows)
    horizons_out, _ = _summarize_variant_dataframe(
        primary_df, strategy_direction, horizons, daily_bench_by_h, include_managed=False
    )

    pdiag = (
        compute_portfolio_diagnostics(primary_df["signal_date"].tolist(), primary_df["stock_id"].tolist())
        if not primary_df.empty
        else {"avg_daily_picks": 0.0, "max_daily_picks": 0, "turnover_pct": None, "distinct_stocks": 0}
    )

    primary_h = 5 if 5 in horizons else horizons[0]
    if horizons_out[f"{primary_h}d"]["sample_count"] == 0:
        for h in horizons:
            if horizons_out[f"{h}d"]["sample_count"] > 0:
                primary_h = h
                break

    if not primary_df.empty:
        by_regime, by_year, pos_years, yrs_tested = _summarize_regime_and_year(
            net_returns=primary_df[f"return_{primary_h}d_pct"].to_numpy(dtype=np.float64),
            gross_returns=primary_df[f"gross_return_{primary_h}d_pct"].to_numpy(dtype=np.float64),
            exit_dates=primary_df[f"exit_date_{primary_h}d"].to_numpy(dtype=object),
            signal_dates=primary_df["signal_date"].to_numpy(dtype=object),
            trade_directions=primary_df["direction"].to_numpy(dtype=object),
            regimes=primary_df["regime"].to_numpy(dtype=object),
            years=primary_df["year"].to_numpy(dtype=np.float64),
            strategy_direction=strategy_direction,
            horizon_days=float(primary_h),
            benchmark_by_date=daily_bench_by_h.get(primary_h),
        )
    else:
        by_regime, by_year, pos_years, yrs_tested = {}, {}, 0, 0

    sub_buckets: dict[str, dict[str, Any]] = {}
    for b_name in sorted(bucket_rows):
        b_df = pd.DataFrame(bucket_rows[b_name])
        b_dir_set = bucket_dirs.get(b_name, {"long"})
        b_dir = next(iter(b_dir_set)) if len(b_dir_set) == 1 else "directional"
        b_horizons, _ = _summarize_variant_dataframe(
            b_df, b_dir, horizons, daily_bench_by_h, include_managed=False
        )
        pm = b_horizons[f"{primary_h}d"]
        sub_buckets[b_name] = {
            "direction": b_dir,
            "sample_count": pm["sample_count"],
            "win_rate_pct": pm["win_rate_pct"],
            "avg_net_return_pct": pm["avg_net_return_pct"],
            "benchmark_return_pct": pm["benchmark_return_pct"],
            "excess_return_pct": pm["excess_return_pct"],
            "profit_factor": pm["profit_factor"],
            "daily_t_stat": pm["daily_t_stat"],
            "horizons": b_horizons,
        }

    cross_sec: dict[str, Any] | None = None
    if enable_cross_sectional:
        orient = (
            "risk_inverted_higher_risk_predicts_lower_return"
            if strategy_direction == "avoid"
            else "bullish_higher_is_better"
        )
        cross_sec = compute_cross_sectional_metrics(
            pd.DataFrame(ic_rows),
            score_col="score",
            horizons=horizons,
            min_cross_section=5,
            score_orientation=orient,
        )

    max_n = max((int(h_d["sample_count"]) for h_d in horizons_out.values()), default=0)
    status = "ready" if max_n >= 30 else "insufficient"
    proxy_share = (
        round(100.0 * primary_proxy_cnt / float(primary_total_cnt), 2)
        if primary_total_cnt > 0
        else 0.0
    )

    data_window: dict[str, Any] = {
        "first_date": evaluated_dates[0],
        "last_date": evaluated_dates[-1],
        "evaluated_dates": len(evaluated_dates),
        "signal_count": int(len(primary_df)),
        "distinct_stocks": pdiag["distinct_stocks"],
        "proxy_share_pct": proxy_share,
        "pit_caveats": caveats,
    }
    if sampling_stride > 1:
        data_window["sampling_stride"] = int(sampling_stride)
        data_window["total_window_dates"] = int(total_window_dates or len(evaluated_dates))

    return {
        "strategy_id": strategy_id,
        "display_name": display_name,
        "category": category,
        "direction": strategy_direction,
        "status": status,
        "reason": None if status == "ready" else "sample_count_below_30",
        "data_window": data_window,
        "skipped_counts": skipped,
        "horizons": horizons_out,
        "managed_metrics": None,
        "cross_sectional": cross_sec,
        "portfolio_diagnostics": pdiag,
        "by_regime": by_regime,
        "by_year": by_year,
        "positive_years": pos_years,
        "years_tested": yrs_tested,
        "sub_buckets": sub_buckets,
    }


def _apply_date_budget(
    eligible_dates: list[date],
    universe_size: int,
    stock_date_budget: int,
    max_eval_dates: int | None,
    *,
    hard_max_dates: int | None = None,
    stride_trigger_dates: int | None = None,
    work_trigger: int | None = None,
    min_strided_dates: int = _SCREENER_MIN_STRIDED_DATES,
    anchor_pos: dict[date, int] | None = None,
    anchor_len: int | None = None,
) -> tuple[list[date], int]:
    """Return (selected_dates, sampling_stride) deterministically from eligible_dates <= effective_end_d.

    - Always stride=1 when max_eval_dates is None and eligible_dates stays within both
      stride_trigger_dates and work_trigger / stock_date_budget (so short/test windows
      never stride unexpectedly).
    - When striding activates and anchor_pos/anchor_len are supplied (and eligible_dates
      covers >= 70% of the anchor calendar), aligns stride phase to anchor_pos so shared
      per-date caches (valuation_cache, seven_cache, high_risk_cache, read-only SQL cache)
      achieve ~100% cache hit rates while staying strictly strategy-subset-independent and
      100% PIT-invariant.
    """
    if max_eval_dates is not None and (
        isinstance(max_eval_dates, bool) or not isinstance(max_eval_dates, int) or max_eval_dates <= 0
    ):
        raise ValueError(f"max_eval_dates must be a positive integer or None, got {max_eval_dates!r}")
    if not eligible_dates:
        return [], 1
    n_elig = len(eligible_dates)
    if max_eval_dates is not None:
        if n_elig <= max_eval_dates:
            return eligible_dates, 1
        if max_eval_dates == 1:
            return [eligible_dates[-1]], (n_elig if n_elig > 1 else 1)
        stride = max(1, math.ceil(n_elig / float(max_eval_dates)))
        selected = [eligible_dates[i] for i in range(0, n_elig, stride)]
        if selected[-1] != eligible_dates[-1]:
            selected.append(eligible_dates[-1])
        if len(selected) >= n_elig:
            return eligible_dates, 1
        return selected, stride

    est_work = n_elig * max(1, universe_size)
    eff_work_trigger = min(stock_date_budget, work_trigger) if work_trigger is not None else stock_date_budget
    exceeds_work = est_work > eff_work_trigger
    trigger = stride_trigger_dates if stride_trigger_dates is not None else hard_max_dates
    exceeds_len = (trigger is not None) and (n_elig > trigger)
    if not exceeds_work and not exceeds_len:
        return eligible_dates, 1

    work_cap = max(min_strided_dates, stock_date_budget // max(1, universe_size))
    max_dates = min(hard_max_dates, work_cap) if hard_max_dates is not None else work_cap
    max_dates = max(1, max_dates)
    if n_elig <= max_dates:
        return eligible_dates, 1
    if max_dates == 1:
        return [eligible_dates[-1]], (n_elig if n_elig > 1 else 1)

    if (
        anchor_pos is not None
        and anchor_len is not None
        and anchor_len >= n_elig
        and n_elig >= int(0.7 * anchor_len)
    ):
        overlap = sum(1 for d in eligible_dates if d in anchor_pos)
        if overlap >= int(0.7 * anchor_len) and overlap >= int(0.9 * n_elig):
            stride = max(1, math.ceil(anchor_len / float(max_dates)))
            if stride <= 1:
                return eligible_dates, 1
            selected = [d for d in eligible_dates if (anchor_pos.get(d, -1) % stride) == 0]
            if not selected:
                selected = [eligible_dates[0]]
            if selected[-1] != eligible_dates[-1]:
                selected.append(eligible_dates[-1])
            min_required = min(min_strided_dates, max_dates, n_elig)
            if max_dates < min_strided_dates or len(selected) >= min_required:
                if len(selected) >= n_elig:
                    return eligible_dates, 1
                return selected, stride

    stride = max(1, math.ceil(n_elig / float(max_dates)))
    if stride <= 1:
        return eligible_dates, 1
    selected = [eligible_dates[i] for i in range(0, n_elig, stride)]
    if selected[-1] != eligible_dates[-1]:
        selected.append(eligible_dates[-1])
    if len(selected) >= n_elig:
        return eligible_dates, 1
    return selected, stride


def _aggregate_week_slice(daily_slice: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate one contiguous ISO week of daily bar dicts matching kline_read._aggregate bit-for-bit."""
    first = daily_slice[0]
    last = daily_slice[-1]
    return {
        "date": last["date"],
        "open": first["open"],
        "high": max(b["high"] for b in daily_slice),
        "low": min(b["low"] for b in daily_slice),
        "close": last["close"],
        "volume": sum(int(b["volume"]) for b in daily_slice),
        "ma20": None,
        "kd_k": None,
        "kd_d": None,
        "boll_upper": None,
        "boll_mid": None,
        "boll_lower": None,
        "bars": len(daily_slice),
    }


def _precompute_weekly_runs(
    daily_bars: list[dict[str, Any]],
    iso_week_by_date: dict[str, str],
) -> tuple[list[int], list[int], list[dict[str, Any]]]:
    """Precompute contiguous ISO-week bar runs ONCE per stock (eliminating repeated datetime.strptime)."""
    n = len(daily_bars)
    if n == 0:
        return [], [], []
    w_starts: list[int] = []
    w_ends: list[int] = []
    w_bars: list[dict[str, Any]] = []
    run_s = 0
    cur_k = iso_week_by_date[daily_bars[0]["date"]]
    for i in range(1, n):
        wk = iso_week_by_date[daily_bars[i]["date"]]
        if wk != cur_k:
            w_starts.append(run_s)
            w_ends.append(i)
            w_bars.append(_aggregate_week_slice(daily_bars[run_s:i]))
            run_s = i
            cur_k = wk
    w_starts.append(run_s)
    w_ends.append(n)
    w_bars.append(_aggregate_week_slice(daily_bars[run_s:n]))
    return w_starts, w_ends, w_bars


def _slice_precomputed_weekly_bars(
    daily_bars: list[dict[str, Any]],
    w_starts: list[int],
    w_ends: list[int],
    w_bars: list[dict[str, Any]],
    start_i: int,
    end_i: int,
) -> list[dict[str, Any]]:
    """Reconstruct exact kline_read.aggregate_kline_bars(daily_bars[start_i:end_i], 'W')[-200:] in O(weeks)."""
    if start_i >= end_i or not w_bars:
        return []
    first_w = bisect_right(w_ends, start_i)
    last_w = bisect_left(w_starts, end_i) - 1
    if first_w > last_w or first_w >= len(w_bars) or last_w < 0:
        return []
    if first_w == last_w:
        if w_starts[first_w] == start_i and w_ends[first_w] == end_i:
            return [w_bars[first_w]]
        return [_aggregate_week_slice(daily_bars[start_i:end_i])]

    # Only last 200 weekly bars are needed (matching pattern_ranker.py:301 [-200:])
    eff_first = max(first_w, last_w - 199)
    out: list[dict[str, Any]] = []
    if eff_first == first_w and w_starts[first_w] < start_i:
        out.append(_aggregate_week_slice(daily_bars[start_i : w_ends[first_w]]))
    else:
        out.append(w_bars[eff_first])
    if eff_first + 1 < last_w:
        out.extend(w_bars[eff_first + 1 : last_w])
    if w_ends[last_w] > end_i:
        out.append(_aggregate_week_slice(daily_bars[w_starts[last_w] : end_i]))
    else:
        out.append(w_bars[last_w])
    return out[-200:]


def _compute_pattern_rankings_pit_fast(
    as_of: date,
    active_items: list[tuple[str, str, list[dict[str, Any]], list[dict[str, Any]]]],
    *,
    top_n: int = 20,
    min_volume: float = 0.0,
) -> dict[str, Any]:
    """Bit-for-bit equivalent of pattern_ranker.compute_pattern_rankings_pit using precomputed weekly bars."""
    top_n_int = max(1, int(top_n))
    pool_n = max(top_n_int, pattern_ranker.MASTER_CACHE_TOP_N)
    min_vol = float(min_volume or 0.0)
    buckets: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    processed = 0
    skipped = 0

    for sid, name, daily_bars, weekly_bars in active_items:
        processed += 1
        if not daily_bars or len(daily_bars) < 40:
            skipped += 1
            continue
        daily_volume = pattern_ranker._last_volume(daily_bars)
        for tf, bars in (("D", daily_bars), ("W", weekly_bars)):
            if not bars or len(bars) < 40:
                skipped += 1
                continue
            volume = pattern_ranker._last_volume(bars)
            min_vol_gate = min_vol * (5.0 if tf == "W" else 1.0)
            if volume < min_vol_gate:
                continue
            close = pattern_ranker._close_price(bars)
            try:
                patterns = detect_all_rule(bars, tf=tf)
            except Exception:
                skipped += 1
                continue
            for p in patterns:
                pid = str(p.get("pattern_id") or "").strip()
                if not pid:
                    continue
                direction, pattern_id = pattern_ranker._rank_bucket_key(p)
                buckets.setdefault((tf, direction, pattern_id), []).append(
                    {
                        "stock_id": sid,
                        "name": name,
                        "timeframe": tf,
                        "direction": direction,
                        "pattern_id": pattern_id,
                        "name_zh": p.get("name_zh") or pattern_id,
                        "confidence": float(p.get("confidence") or 0.0),
                        "score": pattern_ranker._score_pattern(p),
                        "last_anchor_date": pattern_ranker._last_anchor_date(p),
                        "close_price": close,
                        "volume": daily_volume if tf == "D" else volume,
                        "entry_price": p.get("entry_price"),
                        "target_price": p.get("target_price"),
                        "stop_loss": p.get("stop_loss"),
                        "volume_ratio": p.get("volume_ratio"),
                        "volume_confirmed": p.get("volume_confirmed"),
                        "source": p.get("source") or "rule",
                        "pattern": p,
                    }
                )

    for items in buckets.values():
        items.sort(key=lambda x: str(x.get("stock_id") or ""))
        items.sort(
            key=lambda x: (
                x.get("score") or 0,
                x.get("confidence") or 0,
                x.get("last_anchor_date") or "",
                x.get("volume_ratio") or 0,
            ),
            reverse=True,
        )

    ranked_rows: list[dict[str, Any]] = []
    section_map: dict[tuple[str, str, str], dict[str, Any]] = {}
    summary_acc: dict[str, dict[str, Any]] = {}

    for key in sorted(buckets.keys()):
        tf, direction, pattern_id = key
        items = buckets[key][:pool_n]
        for rank_no, item in enumerate(items, start=1):
            vol_conf = bool(item["volume_confirmed"]) if item["volume_confirmed"] is not None else None
            pattern = item["pattern"] if isinstance(item.get("pattern"), dict) else {}
            row = {
                "timeframe": tf,
                "direction": direction,
                "pattern_id": pattern_id,
                "rank_no": rank_no,
                "stock_id": item["stock_id"],
                "name": item["name"],
                "confidence": item["confidence"],
                "score": item["score"],
                "last_anchor_date": item["last_anchor_date"],
                "close_price": item["close_price"],
                "volume": item["volume"],
                "entry_price": item["entry_price"],
                "target_price": item["target_price"],
                "stop_loss": item["stop_loss"],
                "volume_ratio": item["volume_ratio"],
                "volume_confirmed": vol_conf,
                "source": item["source"],
                "name_zh": item.get("name_zh") or pattern.get("name_zh") or pattern_id,
                "pattern": pattern,
            }
            ranked_rows.append(row)

            if key not in section_map:
                section_map[key] = {
                    "timeframe": tf,
                    "direction": direction,
                    "pattern_id": pattern_id,
                    "name_zh": pattern.get("name_zh") or pattern_id,
                    **pattern_ranker._build_section_meta(tf, direction, pattern_id),
                    "items": [],
                }
            if len(section_map[key]["items"]) < top_n_int:
                item_meta = pattern_ranker._extract_item_pattern_meta(
                    pattern,
                    tf=tf,
                    direction=direction,
                    pattern_id=pattern_id,
                )
                section_map[key]["items"].append(
                    {
                        "rank_no": len(section_map[key]["items"]) + 1,
                        "stock_id": row["stock_id"],
                        "name": row["name"],
                        "confidence": row["confidence"],
                        "score": row["score"],
                        "last_anchor_date": row["last_anchor_date"],
                        "close_price": row["close_price"],
                        "volume": row["volume"],
                        "entry_price": row["entry_price"],
                        "target_price": row["target_price"],
                        "stop_loss": row["stop_loss"],
                        "volume_ratio": row["volume_ratio"],
                        "volume_confirmed": vol_conf,
                        "source": row["source"],
                        **item_meta,
                    }
                )

            if direction in {"bullish", "bearish"} and pattern_ranker._is_weighted_eligible(row, pattern):
                sid = str(row["stock_id"])
                acc = summary_acc.get(sid)
                if acc is None:
                    acc = {
                        "stock_id": sid,
                        "name": row["name"],
                        "bullish_score": 0.0,
                        "bearish_score": 0.0,
                        "bullish_count": 0,
                        "bearish_count": 0,
                        "volume": row["volume"],
                    }
                    summary_acc[sid] = acc
                if tf == "D" and row["volume"] is not None:
                    acc["volume"] = row["volume"]
                sig_score = pattern_ranker._weighted_signal_score(row, pattern)
                if direction == "bullish":
                    acc["bullish_score"] += sig_score
                    acc["bullish_count"] += 1
                else:
                    acc["bearish_score"] += sig_score
                    acc["bearish_count"] += 1

    sections = list(section_map.values())
    sections.sort(key=pattern_ranker._section_sort_key)
    weighted_rankings = pattern_ranker._build_weighted_rankings(ranked_rows, top_n_int)

    stock_summary: dict[str, dict[str, Any]] = {}
    for sid, acc in summary_acc.items():
        bullish = float(acc["bullish_score"])
        bearish = float(acc["bearish_score"])
        net = bullish - bearish
        stock_summary[sid] = {
            "stock_id": sid,
            "name": acc["name"],
            "net_weighted_score": round(net, 4),
            "bullish_score": round(bullish, 4),
            "bearish_score": round(bearish, 4),
            "bullish_count": int(acc["bullish_count"]),
            "bearish_count": int(acc["bearish_count"]),
            "volume": acc["volume"],
            "direction": "bullish" if net > 0 else ("bearish" if net < 0 else "neutral"),
        }

    return {
        "as_of": as_of.isoformat(),
        "top_n": top_n_int,
        "master_top_n": pool_n,
        "min_volume": min_vol,
        "processed": processed,
        "skipped": skipped,
        "bucket_count": len(buckets),
        "sections": sections,
        "weighted_rankings": weighted_rankings,
        "stock_summary": stock_summary,
        "empirical_scorecard": pattern_ranker.get_empirical_scorecard(),
    }


def _distinct_table_dates(
    db: Session,
    table: str,
    existing_tables: set[str],
    *,
    where_extra: str = "",
    params: dict[str, Any] | None = None,
) -> list[date]:
    if table not in existing_tables:
        return []
    where_clause = f"WHERE date IS NOT NULL {where_extra}"
    rows = db.execute(
        text(f'SELECT DISTINCT date FROM "{table}" {where_clause} ORDER BY date'),
        params or {},
    ).fetchall()
    out: list[date] = []
    for r in rows:
        if not r or r[0] is None:
            continue
        cd = _canonical_date_str(r[0])
        if cd is not None:
            try:
                out.append(date.fromisoformat(cd))
            except ValueError:
                pass
    return sorted(set(out))


def _bulk_institutional_nets_exact_windows(
    db: Session,
    as_of: date,
    lookbacks: tuple[int, ...] = (1, 5, 10),
    strict_recency: bool = True,
) -> dict[str, dict[int, float | None]]:
    """Bulk institutional Foreign+Trust net lots matching screening_engine._get_institutional_net exactly.

    Runs ONE SQL query over the maximum holiday window and filters each lookback lb
    strictly to row_date > as_of - timedelta(days=max(25, lb * 3 + 12)) (25d/27d/42d).
    """
    if not lookbacks:
        return {}

    def _safe_minus(d_val: date, days_back: int) -> date:
        try:
            return d_val - timedelta(days=days_back)
        except OverflowError:
            return date.min

    start_by_lb = {lb: _safe_minus(as_of, max(25, int(lb) * 3 + 12)) for lb in lookbacks}
    earliest_start = min(start_by_lb.values())
    rows = db.execute(
        text(
            """
            SELECT stock_id, date, buy, sell
            FROM institutional_daily
            WHERE name IN ('Foreign_Investor', 'Investment_Trust')
              AND date <= :ed AND date > :sd
            ORDER BY stock_id, date
            """
        ),
        {"ed": as_of.isoformat(), "sd": earliest_start.isoformat()},
    ).fetchall()
    if not rows:
        return {}

    daily_by_sid: dict[str, dict[date, float]] = {}
    for r in rows:
        if not r or not r[0] or r[1] is None:
            continue
        cd = _canonical_date_str(r[1])
        if cd is None:
            continue
        try:
            d_obj = date.fromisoformat(cd)
        except ValueError:
            continue
        try:
            b_val = float(r[2]) if r[2] is not None else 0.0
        except (TypeError, ValueError):
            b_val = 0.0
        try:
            s_val = float(r[3]) if r[3] is not None else 0.0
        except (TypeError, ValueError):
            s_val = 0.0
        if not math.isfinite(b_val):
            b_val = 0.0
        if not math.isfinite(s_val):
            s_val = 0.0
        # institutional_daily stores shares; convert to board lots once (/ 1000.0).
        net_lots = (b_val - s_val) / 1000.0
        if not math.isfinite(net_lots):
            net_lots = 0.0
        dmap = daily_by_sid.setdefault(str(r[0]), {})
        dmap[d_obj] = dmap.get(d_obj, 0.0) + net_lots

    out: dict[str, dict[int, float | None]] = {}
    for sid, dmap in daily_by_sid.items():
        ordered = sorted(dmap.items())
        if not ordered:
            continue
        nets: dict[int, float | None] = {}
        for lb in lookbacks:
            lb_start = start_by_lb[lb]
            sub = [(dt, val) for dt, val in ordered if dt > lb_start]
            if not sub:
                nets[lb] = None
            elif strict_recency and sub[-1][0] != as_of:
                nets[lb] = None
            elif len(sub) < lb:
                nets[lb] = None
            else:
                total = float(sum(val for _, val in sub[-lb:]))
                nets[lb] = total if math.isfinite(total) else None
        out[sid] = nets
    return out


def _evaluate_all_screeners(
    db: Session,
    existing_tables: set[str],
    table_columns: dict[str, set[str]],
    requested_screeners: list[str],
    price_index: ForwardPriceIndex,
    equity_sids: set[str],
    features: pd.DataFrame,
    mv_hist: dict[str, np.ndarray],
    *,
    eval_start_d: date | None,
    eval_end_d: date | None,
    horizons: Sequence[int],
    daily_bench_by_h: dict[int, dict[str, float]],
    regime_by_date: dict[str, str],
    use_adjusted: bool,
    max_eval_dates: int | None,
) -> dict[str, dict[str, Any]]:
    if not requested_screeners:
        return {}

    req_set = set(requested_screeners)
    kline_cols = table_columns.get("kline_technical", set())

    # Trading dates & active equity count strictly within [eval_start_d, eval_end_d] (100% PIT-invariant)
    all_eq_dates_set: set[date] = set()
    active_window_sids: set[str] = set()
    start_iso_cmp = eval_start_d.isoformat() if eval_start_d is not None else None
    end_iso_cmp = eval_end_d.isoformat() if eval_end_d is not None else None
    for sid in equity_sids:
        ser = price_index.get(sid)
        if ser is None:
            continue
        lo = bisect_left(ser.dates, start_iso_cmp) if start_iso_cmp is not None else 0
        hi = bisect_right(ser.dates, end_iso_cmp) if end_iso_cmp is not None else len(ser.dates)
        if lo < hi:
            active_window_sids.add(sid)
            for d_iso in ser.dates[lo:hi]:
                all_eq_dates_set.add(date.fromisoformat(d_iso))
    all_kline_dates = sorted(all_eq_dates_set)
    anchor_pos: dict[date, int] = {d: idx for idx, d in enumerate(all_kline_dates)}
    anchor_len = len(all_kline_dates)
    window_universe_size = max(1, len(active_window_sids))

    end_iso = eval_end_d.isoformat() if eval_end_d is not None else (
        all_kline_dates[-1].isoformat() if all_kline_dates else date.today().isoformat()
    )
    cutoff_end_d = eval_end_d if eval_end_d is not None else date.fromisoformat(end_iso)
    start_iso = eval_start_d.isoformat() if eval_start_d is not None else (
        all_kline_dates[0].isoformat() if all_kline_dates else "1900-01-01"
    )

    # Bounded read-only SELECT/PRAGMA query cache shared across aligned screener evaluations
    cached_db = _CachedReadOnlySession(db)

    # Pre-query auxiliary table date sets once
    inst_dates = set(
        _distinct_table_dates(
            cached_db, "institutional_daily", existing_tables,
            where_extra="AND date <= :ed", params={"ed": end_iso},
        )
    )
    chip_dates = set(
        _distinct_table_dates(
            cached_db, "daily_chip", existing_tables,
            where_extra="AND date <= :ed", params={"ed": end_iso},
        )
    )
    tdcc_dates_all = _distinct_table_dates(
        cached_db, "custodian_shareholders", existing_tables,
        where_extra="AND date < :ed", params={"ed": end_iso},
    )
    trust_dates_all = _distinct_table_dates(
        cached_db, "institutional_daily", existing_tables,
        where_extra="AND name = 'Investment_Trust' AND date <= :ed", params={"ed": end_iso},
    )
    flow_union_dates = inst_dates | chip_dates
    flow_anchor_dates = [d for d in all_kline_dates if d in flow_union_dates]
    flow_anchor_pos: dict[date, int] = (
        {d: idx for idx, d in enumerate(flow_anchor_dates)} if flow_anchor_dates else anchor_pos
    )
    flow_anchor_len = len(flow_anchor_dates) if flow_anchor_dates else anchor_len

    # Shared per-date caches (avoid duplicate SQL across seven_factors/high_risk/generate_signal & valuation/entry)
    seven_cache: dict[str, list[dict[str, Any]]] = {}
    high_risk_cache: dict[str, list[dict[str, Any]]] = {}
    valuation_cache: dict[str, dict[str, dict[str, Any]]] = {}

    has_kd_cols = {"kd_k", "kd_d"} <= kline_cols
    has_ma20_cols = {"ma20", "ma20_slope_pct"} <= kline_cols
    has_theme_rows = False
    if "stock_theme_cache" in existing_tables:
        cnt_row = cached_db.execute(text("SELECT COUNT(*) FROM stock_theme_cache")).fetchone()
        has_theme_rows = bool(cnt_row and int(cnt_row[0] or 0) > 0)

    def _get_seven(d: date) -> list[dict[str, Any]]:
        d_iso = d.isoformat()
        if d_iso not in seven_cache:
            seven_cache[d_iso] = screening_seven_factors(
                cached_db,
                d,
                min_volume=1000,
                consecutive_days=3,
                use_branch=("daily_chip" in existing_tables),
                strict_recency=True,
            )
        return seven_cache[d_iso]

    def _get_high_risk(d: date) -> list[dict[str, Any]]:
        d_iso = d.isoformat()
        if d_iso not in high_risk_cache:
            if (
                "custodian_shareholders" in existing_tables
                and "institutional_daily" in existing_tables
                and has_kd_cols
                and len(tdcc_dates_all) >= 2
                and d > tdcc_dates_all[1]
            ):
                high_risk_cache[d_iso] = screening_high_risk(
                    cached_db,
                    d,
                    lookback_short=5,
                    rise_threshold_pct=10.0,
                    min_volume=1000,
                    use_branch_for_main=("daily_chip" in existing_tables),
                    strict_recency=True,
                    strict_pit=True,
                )
            else:
                high_risk_cache[d_iso] = []
        return high_risk_cache[d_iso]

    def _get_valuation(d: date) -> dict[str, dict[str, Any]]:
        d_iso = d.isoformat()
        if d_iso not in valuation_cache:
            valuation_cache[d_iso] = evaluate_valuation_pit(cached_db, d)
        return valuation_cache[d_iso]

    results: dict[str, dict[str, Any]] = {}

    # 1. rising_storm
    if "rising_storm" in req_set:
        missing_req = [t for t in ("stock_basic", "kline_technical", "institutional_daily", "custodian_shareholders") if t not in existing_tables]
        if missing_req or not has_kd_cols:
            results["rising_storm"] = _build_unavailable_strategy(
                "rising_storm", horizons, f"missing_required_schema:{','.join(missing_req) or 'kd_columns'}", has_cross_sectional=True
            )
        else:
            flow_dates = inst_dates | chip_dates
            active_dates = [d for d in all_kline_dates if d in flow_dates]
            if not active_dates:
                results["rising_storm"] = _build_unavailable_strategy(
                    "rising_storm", horizons, "no_branch_or_institutional_data", has_cross_sectional=True
                )
            else:
                eval_dates, stride = _apply_date_budget(
                    active_dates,
                    window_universe_size,
                    _HEAVY_SCREENER_STOCK_DATE_BUDGET,
                    max_eval_dates,
                    hard_max_dates=_HEAVY_SCREENER_HARD_MAX_DATES,
                    stride_trigger_dates=_SCREENER_STRIDE_TRIGGER_DATES,
                    work_trigger=_SCREENER_WORK_TRIGGER,
                    anchor_pos=flow_anchor_pos,
                    anchor_len=flow_anchor_len,
                )
                recs: list[SignalRecord] = []
                use_br = "daily_chip" in existing_tables
                for d in eval_dates:
                    d_iso = d.isoformat()
                    items = screening_rising_storm(
                        cached_db, d, min_volume=1000, use_branch_for_main=use_br, strict_recency=True, strict_pit=True
                    )
                    for it in items:
                        sid = str(it["stock_id"])
                        if sid not in equity_sids:
                            continue
                        is_proxy = bool(it.get("main_is_proxy"))
                        recs.append(
                            SignalRecord(
                                strategy_id="rising_storm",
                                stock_id=sid,
                                signal_date=d_iso,
                                direction="long",
                                score=float(it.get("ranking_score") or 0.0),
                                bucket="institutional_proxy" if is_proxy else "broker_branch",
                                is_proxy=is_proxy,
                                include_in_primary=True,
                                include_in_ic=True,
                            )
                        )
                caveats: list[str] = []
                if any(r.is_proxy for r in recs):
                    caveats.append("institutional_proxy_used_for_main_force")
                if len(tdcc_dates_all) < 2:
                    caveats.append("tdcc_custodian_unavailable")
                results["rising_storm"] = _evaluate_signal_records_strategy(
                    "rising_storm",
                    recs,
                    [d.isoformat() for d in eval_dates],
                    price_index,
                    horizons=horizons,
                    daily_bench_by_h=daily_bench_by_h,
                    regime_by_date=regime_by_date,
                    pit_caveats=caveats,
                    use_adjusted=use_adjusted,
                    enable_cross_sectional=True,
                    sampling_stride=stride,
                    total_window_dates=len(active_dates),
                )

    # 2. high_risk
    if "high_risk" in req_set:
        missing_req = [t for t in ("stock_basic", "kline_technical", "institutional_daily", "custodian_shareholders") if t not in existing_tables]
        if missing_req or not has_kd_cols:
            results["high_risk"] = _build_unavailable_strategy(
                "high_risk", horizons, f"missing_required_schema:{','.join(missing_req) or 'kd_columns'}",
                pit_caveats=["avoidance_metric_zero_short_costs"], has_cross_sectional=True,
            )
        elif len(tdcc_dates_all) < 2:
            results["high_risk"] = _build_unavailable_strategy(
                "high_risk", horizons, "insufficient_tdcc_snapshots_need_at_least_2_prior_to_as_of",
                pit_caveats=["avoidance_metric_zero_short_costs"], has_cross_sectional=True,
            )
        else:
            second_tdcc = tdcc_dates_all[1]
            active_dates = [d for d in all_kline_dates if d > second_tdcc]
            if not active_dates:
                results["high_risk"] = _build_unavailable_strategy(
                    "high_risk", horizons, "no_kline_dates_after_second_tdcc_snapshot",
                    pit_caveats=["avoidance_metric_zero_short_costs"], has_cross_sectional=True,
                )
            else:
                eval_dates, stride = _apply_date_budget(
                    active_dates,
                    window_universe_size,
                    _HEAVY_SCREENER_STOCK_DATE_BUDGET,
                    max_eval_dates,
                    hard_max_dates=_HEAVY_SCREENER_HARD_MAX_DATES,
                    stride_trigger_dates=_SCREENER_STRIDE_TRIGGER_DATES,
                    work_trigger=_SCREENER_WORK_TRIGGER,
                    anchor_pos=flow_anchor_pos,
                    anchor_len=flow_anchor_len,
                )
                recs = []
                for d in eval_dates:
                    d_iso = d.isoformat()
                    items = _get_high_risk(d)
                    for it in items:
                        sid = str(it["stock_id"])
                        if sid not in equity_sids:
                            continue
                        is_proxy = bool(it.get("main_is_proxy"))
                        sc_int = int(it.get("score") or 3)
                        recs.append(
                            SignalRecord(
                                strategy_id="high_risk",
                                stock_id=sid,
                                signal_date=d_iso,
                                direction="avoid",
                                score=float(it.get("ranking_score") or sc_int),
                                bucket=f"score_{sc_int}",
                                extra_buckets=("institutional_proxy" if is_proxy else "broker_branch",),
                                is_proxy=is_proxy,
                                include_in_primary=True,
                                include_in_ic=True,
                            )
                        )
                caveats = ["avoidance_metric_zero_short_costs"]
                if any(r.is_proxy for r in recs):
                    caveats.append("institutional_proxy_used_for_main_force")
                if len(tdcc_dates_all) < 8:
                    caveats.append("tdcc_snapshot_sparsity")
                results["high_risk"] = _evaluate_signal_records_strategy(
                    "high_risk",
                    recs,
                    [d.isoformat() for d in eval_dates],
                    price_index,
                    horizons=horizons,
                    daily_bench_by_h=daily_bench_by_h,
                    regime_by_date=regime_by_date,
                    pit_caveats=caveats,
                    use_adjusted=use_adjusted,
                    enable_cross_sectional=True,
                    sampling_stride=stride,
                    total_window_dates=len(active_dates),
                )

    # 3. triple_confirmation
    if "triple_confirmation" in req_set:
        missing_req = [
            t for t in ("stock_basic", "kline_technical", "institutional_daily", "monthly_revenue", "quarterly_eps", "stock_theme_cache")
            if t not in existing_tables
        ]
        if missing_req or not has_ma20_cols:
            results["triple_confirmation"] = _build_unavailable_strategy(
                "triple_confirmation", horizons, f"missing_required_schema:{','.join(missing_req) or 'ma20_columns'}",
                has_cross_sectional=True,
            )
        else:
            # Check >= 3 stocks in at least one precise_group
            grp_row = cached_db.execute(
                text(
                    """
                    SELECT COUNT(*) FROM (
                        SELECT precise_group FROM stock_theme_cache
                        WHERE precise_group IS NOT NULL AND TRIM(precise_group) != ''
                        GROUP BY precise_group HAVING COUNT(*) >= 3
                    )
                    """
                )
            ).fetchone()
            has_theme_group = bool(grp_row and int(grp_row[0] or 0) > 0)

            # Earliest eligible positive revenue & EPS dates
            rev_cols = table_columns.get("monthly_revenue", set())
            ry_e = "revenue_year" if "revenue_year" in rev_cols else "NULL"
            rm_e = "revenue_month" if "revenue_month" in rev_cols else "NULL"
            rev_elig_dates: list[date] = []
            for r in cached_db.execute(
                text(
                    f"SELECT date, {ry_e}, {rm_e} FROM monthly_revenue "
                    "WHERE date <= :ed AND yoy_pct IS NOT NULL "
                    "AND typeof(yoy_pct) IN ('integer', 'real') AND yoy_pct > 0 AND yoy_pct < 9e999"
                ),
                {"ed": end_iso},
            ).fetchall():
                cd = _canonical_date_str(r[0])
                if cd is None:
                    continue
                try:
                    d_obj = date.fromisoformat(cd)
                except (ValueError, OverflowError):
                    continue
                ry = _safe_int_or(r[1], d_obj.year)
                rm = _safe_int_or(r[2], d_obj.month)
                if not (1 <= rm <= 12):
                    rm = d_obj.month
                try:
                    avail = max(d_obj, _revenue_available_after(ry, rm))
                except (ValueError, OverflowError):
                    try:
                        avail = max(d_obj, _revenue_available_after(d_obj.year, d_obj.month))
                    except (ValueError, OverflowError):
                        continue
                if avail <= cutoff_end_d:
                    rev_elig_dates.append(avail)

            eps_cols = table_columns.get("quarterly_eps", set())
            y_e = "year" if "year" in eps_cols else "NULL"
            q_e = "quarter" if "quarter" in eps_cols else "NULL"
            eps_elig_dates: list[date] = []
            for r in cached_db.execute(
                text(
                    f"SELECT date, {y_e}, {q_e} FROM quarterly_eps "
                    "WHERE date <= :ed AND eps_basic IS NOT NULL "
                    "AND typeof(eps_basic) IN ('integer', 'real') AND eps_basic > 0 AND eps_basic < 9e999"
                ),
                {"ed": end_iso},
            ).fetchall():
                cd = _canonical_date_str(r[0])
                if cd is None:
                    continue
                try:
                    d_obj = date.fromisoformat(cd)
                except (ValueError, OverflowError):
                    continue
                yi = _safe_int_or(r[1], d_obj.year)
                default_q = (d_obj.month - 1) // 3 + 1
                qi = _safe_int_or(r[2], default_q)
                if not (1 <= qi <= 4):
                    qi = default_q
                try:
                    avail = max(d_obj, _quarter_available_after(yi, qi))
                except (ValueError, OverflowError):
                    try:
                        avail = max(d_obj, _quarter_available_after(d_obj.year, default_q))
                    except (ValueError, OverflowError):
                        continue
                if avail <= cutoff_end_d:
                    eps_elig_dates.append(avail)

            if not has_theme_group:
                results["triple_confirmation"] = _build_unavailable_strategy(
                    "triple_confirmation", horizons, "no_stock_theme_cache_groups_with_3_plus_stocks", has_cross_sectional=True
                )
            elif len(trust_dates_all) < 2:
                results["triple_confirmation"] = _build_unavailable_strategy(
                    "triple_confirmation", horizons, "no_investment_trust_data", has_cross_sectional=True
                )
            elif not rev_elig_dates or not eps_elig_dates:
                results["triple_confirmation"] = _build_unavailable_strategy(
                    "triple_confirmation", horizons, "no_eligible_revenue_or_eps", has_cross_sectional=True
                )
            else:
                min_fund_d = max(min(rev_elig_dates), min(eps_elig_dates), trust_dates_all[1])
                # Require at least one equity to have >= 80 bars <= d and a trust row within [d-12d, d]
                trust_ords = [td.toordinal() for td in trust_dates_all]
                active_dates: list[date] = []
                for d in all_kline_dates:
                    if d < min_fund_d:
                        continue
                    d_ord = d.toordinal()
                    pos = bisect_right(trust_ords, d_ord) - 1
                    if pos < 1 or (d_ord - trust_ords[pos]) > 12:
                        continue
                    d_iso = d.isoformat()
                    has_80 = False
                    for sid in price_index.active_sids_by_date.get(d_iso, ()):
                        if sid not in equity_sids:
                            continue
                        ser = price_index.get(sid)
                        if ser is not None:
                            idx = ser.date_to_idx.get(d_iso, -1)
                            if idx >= 79:
                                has_80 = True
                                break
                    if has_80:
                        active_dates.append(d)

                if not active_dates:
                    results["triple_confirmation"] = _build_unavailable_strategy(
                        "triple_confirmation", horizons, "no_overlapping_80bar_kline_trust_and_lagged_fundamentals",
                        has_cross_sectional=True,
                    )
                else:
                    eval_dates, stride = _apply_date_budget(
                        active_dates,
                        window_universe_size,
                        _HEAVY_SCREENER_STOCK_DATE_BUDGET,
                        max_eval_dates,
                        hard_max_dates=_HEAVY_SCREENER_HARD_MAX_DATES,
                        stride_trigger_dates=_SCREENER_STRIDE_TRIGGER_DATES,
                        work_trigger=_SCREENER_WORK_TRIGGER,
                        anchor_pos=flow_anchor_pos,
                        anchor_len=flow_anchor_len,
                    )
                    recs = []
                    for d in eval_dates:
                        d_iso = d.isoformat()
                        items = screening_triple_confirmation(
                            cached_db,
                            as_of=d,
                            min_volume=1500,
                            breakout_lookback=100,
                            min_industry_breadth=0.35,
                            pit_strict=True,
                            group_map=None,
                        )
                        for it in items:
                            sid = str(it["stock_id"])
                            if sid not in equity_sids:
                                continue
                            sc = float(it.get("ranking_score") or 0.0)
                            recs.append(
                                SignalRecord(
                                    strategy_id="triple_confirmation",
                                    stock_id=sid,
                                    signal_date=d_iso,
                                    direction="long",
                                    score=sc,
                                    bucket="high_score_80_plus" if sc >= 80.0 else "standard_score",
                                    include_in_primary=True,
                                    include_in_ic=True,
                                )
                            )
                    caveats = ["undated_stock_theme_cache"] if has_theme_rows else []
                    results["triple_confirmation"] = _evaluate_signal_records_strategy(
                        "triple_confirmation",
                        recs,
                        [d.isoformat() for d in eval_dates],
                        price_index,
                        horizons=horizons,
                        daily_bench_by_h=daily_bench_by_h,
                        regime_by_date=regime_by_date,
                        pit_caveats=caveats,
                        use_adjusted=use_adjusted,
                        enable_cross_sectional=True,
                        sampling_stride=stride,
                        total_window_dates=len(active_dates),
                    )

    # 4 & 5. Shared active date-window for seven_factors & generate_signal (aligned w/ high_risk & rising_storm!)
    seven_gen_dates: list[date] = []
    seven_gen_eval_dates: list[date] = []
    seven_gen_stride = 1
    seven_kd_only = False
    if "seven_factors" in req_set or "generate_signal" in req_set:
        flow_dates = inst_dates | chip_dates
        if flow_dates:
            seven_gen_dates = [d for d in all_kline_dates if d in flow_dates]
        elif has_kd_cols and "kline_technical" in existing_tables:
            kd_dates = set(
                _distinct_table_dates(
                    cached_db, "kline_technical", existing_tables,
                    where_extra="AND date BETWEEN :sd AND :ed AND kd_k IS NOT NULL AND kd_d IS NOT NULL",
                    params={"sd": start_iso, "ed": end_iso},
                )
            )
            seven_gen_dates = [d for d in all_kline_dates if d in kd_dates]
            seven_kd_only = True
        if seven_gen_dates:
            seven_gen_eval_dates, seven_gen_stride = _apply_date_budget(
                seven_gen_dates,
                window_universe_size,
                _HEAVY_SCREENER_STOCK_DATE_BUDGET,
                max_eval_dates,
                hard_max_dates=_HEAVY_SCREENER_HARD_MAX_DATES,
                stride_trigger_dates=_SCREENER_STRIDE_TRIGGER_DATES,
                work_trigger=_SCREENER_WORK_TRIGGER,
                anchor_pos=flow_anchor_pos,
                anchor_len=flow_anchor_len,
            )

    # 4. seven_factors
    if "seven_factors" in req_set:
        missing_req = [t for t in ("stock_basic", "kline_technical", "institutional_daily") if t not in existing_tables]
        if missing_req or not has_kd_cols:
            results["seven_factors"] = _build_unavailable_strategy(
                "seven_factors", horizons, f"missing_required_schema:{','.join(missing_req) or 'kd_columns'}",
                has_cross_sectional=True,
            )
        elif not seven_gen_eval_dates:
            results["seven_factors"] = _build_unavailable_strategy(
                "seven_factors", horizons, "no_flow_or_kd_dates", has_cross_sectional=True
            )
        else:
            recs = []
            avail_counts: list[int] = []
            for d in seven_gen_eval_dates:
                d_iso = d.isoformat()
                all_items = _get_seven(d)
                for it in all_items:
                    sid = str(it["stock_id"])
                    if sid not in equity_sids:
                        continue
                    cb = int(it.get("count_bull") or 0)
                    cr = int(it.get("count_bear") or 0)
                    avail_counts.append(int(it.get("available_count") or 0))
                    net_score = float(cb - cr)
                    if cb >= 5:
                        b_bucket = "bull_5_plus"
                    elif cb >= 3:
                        b_bucket = "bull_3_4"
                    elif cb == 2:
                        b_bucket = "bull_2"
                    elif cb == 1:
                        b_bucket = "bull_1"
                    else:
                        b_bucket = None

                    recs.append(
                        SignalRecord(
                            strategy_id="seven_factors",
                            stock_id=sid,
                            signal_date=d_iso,
                            direction="long",
                            score=net_score,
                            bucket=b_bucket,
                            include_in_primary=(cb >= 1),
                            include_in_ic=True,
                        )
                    )
                    if cr >= 1:
                        extra_b = ("bear_3_plus",) if cr >= 3 else ()
                        recs.append(
                            SignalRecord(
                                strategy_id="seven_factors",
                                stock_id=sid,
                                signal_date=d_iso,
                                direction="avoid",
                                score=None,
                                bucket="bear_1_plus",
                                extra_buckets=extra_b,
                                include_in_primary=False,
                                include_in_ic=False,
                            )
                        )
            caveats = []
            if seven_kd_only:
                caveats.append("kd_only_no_institutional_or_branch_data")
            elif avail_counts and float(np.mean(avail_counts)) < 7.0:
                caveats.append("partial_factor_coverage_missing_branch_or_institutional")
            results["seven_factors"] = _evaluate_signal_records_strategy(
                "seven_factors",
                recs,
                [d.isoformat() for d in seven_gen_eval_dates],
                price_index,
                horizons=horizons,
                daily_bench_by_h=daily_bench_by_h,
                regime_by_date=regime_by_date,
                pit_caveats=caveats,
                use_adjusted=use_adjusted,
                enable_cross_sectional=True,
                sampling_stride=seven_gen_stride,
                total_window_dates=len(seven_gen_dates),
            )

    # 5. generate_signal (bulk PIT parity with screening_engine.generate_signal — ZERO N×stock SQL!)
    if "generate_signal" in req_set:
        missing_req = [t for t in ("stock_basic", "kline_technical", "institutional_daily") if t not in existing_tables]
        if missing_req or not has_kd_cols:
            results["generate_signal"] = _build_unavailable_strategy(
                "generate_signal", horizons, f"missing_required_schema:{','.join(missing_req) or 'kd_columns'}",
                has_cross_sectional=True,
            )
        elif not seven_gen_eval_dates:
            results["generate_signal"] = _build_unavailable_strategy(
                "generate_signal", horizons, "no_flow_or_kd_dates", has_cross_sectional=True
            )
        else:
            recs = []
            for d in seven_gen_eval_dates:
                d_iso = d.isoformat()
                seven_items = _get_seven(d)
                if not seven_items:
                    continue
                hr_items = _get_high_risk(d)
                hr_set = {str(x["stock_id"]) for x in hr_items if str(x["stock_id"]) in equity_sids}
                inst_nets = _bulk_institutional_nets_exact_windows(cached_db, d, (1, 5, 10), strict_recency=True)

                for s_item in seven_items:
                    sid = str(s_item["stock_id"])
                    if sid not in equity_sids:
                        continue
                    count_bull = int(s_item.get("count_bull") or 0)
                    count_bear = int(s_item.get("count_bear") or 0)
                    net_score = int(s_item.get("net_score") if s_item.get("net_score") is not None else (count_bull - count_bear))
                    if sid in hr_set:
                        label = "strong_sell"
                    elif count_bear >= 4 and net_score <= -3:
                        label = "strong_sell"
                    elif count_bull >= 4 and count_bear == 0:
                        label = "strong_buy"
                    else:
                        nets = inst_nets.get(sid, {})
                        m1, m5, m10 = nets.get(1), nets.get(5), nets.get(10)
                        # Exact parity with screening_engine._kd_cross & bulk_kd_cross (>= 2 valid KD bars in (as_of - 42d, as_of])
                        kd_val = s_item.get("kd")
                        if (count_bear > count_bull and count_bear >= 2) or (
                            m1 is not None and m5 is not None and m1 < 0 and m5 < 0 and kd_val == "death" and net_score <= 0
                        ):
                            label = "normal_sell"
                        elif (
                            m1 and m5 and m10 and m1 > 0 and m5 > 0 and m10 > 0 and kd_val == "golden" and net_score >= 0
                        ) or (count_bull >= 3 and net_score >= 2):
                            label = "normal_buy"
                        elif net_score > 0:
                            label = "observe_buy"
                        else:
                            label = "neutral"

                    sc, side, inc_prim, extra_b = _GENERATE_SIGNAL_SPEC[label]
                    recs.append(
                        SignalRecord(
                            strategy_id="generate_signal",
                            stock_id=sid,
                            signal_date=d_iso,
                            direction=side,
                            score=sc,
                            bucket=label,
                            extra_buckets=extra_b,
                            include_in_primary=inc_prim,
                            include_in_ic=True,
                        )
                    )
            caveats = ["liquid_universe_min_volume_1000_applied_matching_seven_factors"]
            if seven_kd_only:
                caveats.append("kd_only_no_institutional_or_branch_data")
            results["generate_signal"] = _evaluate_signal_records_strategy(
                "generate_signal",
                recs,
                [d.isoformat() for d in seven_gen_eval_dates],
                price_index,
                horizons=horizons,
                daily_bench_by_h=daily_bench_by_h,
                regime_by_date=regime_by_date,
                pit_caveats=caveats,
                use_adjusted=use_adjusted,
                enable_cross_sectional=True,
                sampling_stride=seven_gen_stride,
                total_window_dates=len(seven_gen_dates),
            )
    seven_cache.clear()
    high_risk_cache.clear()

    # 6. pattern_rankings
    if "pattern_rankings" in req_set:
        if "stock_basic" not in existing_tables or "kline_technical" not in existing_tables:
            results["pattern_rankings"] = _build_unavailable_strategy(
                "pattern_rankings", horizons, "missing_stock_basic_or_kline_technical", has_cross_sectional=True
            )
        else:
            name_rows = cached_db.execute(
                text(
                    """
                    SELECT stock_id, COALESCE(name, '')
                    FROM stock_basic
                    WHERE LENGTH(stock_id) = 4 AND stock_id GLOB '[0-9][0-9][0-9][0-9]'
                    ORDER BY stock_id
                    """
                )
            ).fetchall()
            name_map = {str(r[0]): str(r[1] or "") for r in name_rows if r and r[0]}
            # Precompute ISO week keys ONCE across unique dates (eliminating repeated datetime.strptime!)
            iso_week_by_date: dict[str, str] = {}
            for d_iso in price_index.all_dates_iso:
                iso_cal = date.fromisoformat(d_iso).isocalendar()
                iso_week_by_date[d_iso] = f"{iso_cal[0]}-W{iso_cal[1]:02d}"

            # Prebuild bar dict lists & weekly runs ONCE from ForwardPriceIndex (zero per-date SQL!)
            bars_by_sid: dict[str, list[dict[str, Any]]] = {}
            dates_by_sid: dict[str, list[str]] = {}
            weekly_runs_by_sid: dict[str, tuple[list[int], list[int], list[dict[str, Any]]]] = {}
            for sid in sorted(name_map):
                if sid not in equity_sids:
                    continue
                ser = price_index.get(sid)
                if ser is None:
                    continue
                end_n = bisect_right(ser.dates, end_iso)
                if end_n < 40:
                    continue
                b_list = [
                    {
                        "date": ser.dates[i],
                        "open": float(ser.opens[i]),
                        "high": float(ser.highs[i]),
                        "low": float(ser.lows[i]),
                        "close": float(ser.closes[i]),
                        "volume": int(ser.volumes[i]),
                    }
                    for i in range(end_n)
                ]
                bars_by_sid[sid] = b_list
                dates_by_sid[sid] = ser.dates[:end_n]
                weekly_runs_by_sid[sid] = _precompute_weekly_runs(b_list, iso_week_by_date)

            eligible_dates: list[date] = []
            for d in all_kline_dates:
                d_iso = d.isoformat()
                for sid in dates_by_sid:
                    idx = price_index.series_by_stock[sid].date_to_idx.get(d_iso, -1)
                    if idx >= 39:
                        eligible_dates.append(d)
                        break

            if not eligible_dates:
                results["pattern_rankings"] = _build_unavailable_strategy(
                    "pattern_rankings", horizons, "insufficient_kline_history_need_40_bars", has_cross_sectional=True
                )
            else:
                eval_dates, stride = _apply_date_budget(
                    eligible_dates,
                    min(len(bars_by_sid), window_universe_size),
                    _PATTERN_STOCK_DATE_BUDGET,
                    max_eval_dates,
                    hard_max_dates=_PATTERN_HARD_MAX_DATES,
                    stride_trigger_dates=_SCREENER_STRIDE_TRIGGER_DATES,
                    work_trigger=_SCREENER_WORK_TRIGGER,
                    anchor_pos=anchor_pos,
                    anchor_len=anchor_len,
                )
                recs = []
                for d in eval_dates:
                    d_iso = d.isoformat()
                    active_items: list[tuple[str, str, list[dict[str, Any]], list[dict[str, Any]]]] = []
                    for sid, d_list in dates_by_sid.items():
                        end_i = bisect_right(d_list, d_iso)
                        if end_i >= 40 and d_list[end_i - 1] == d_iso:
                            start_1050 = max(0, end_i - 1050)
                            b_all = bars_by_sid[sid]
                            daily_240 = b_all[max(start_1050, end_i - 240) : end_i]
                            w_starts, w_ends, w_bars = weekly_runs_by_sid[sid]
                            weekly_200 = _slice_precomputed_weekly_bars(
                                b_all, w_starts, w_ends, w_bars, start_1050, end_i
                            )
                            active_items.append((sid, name_map[sid], daily_240, weekly_200))
                    if not active_items:
                        continue
                    payload = _compute_pattern_rankings_pit_fast(
                        d,
                        active_items,
                        top_n=20,
                        min_volume=0,
                    )
                    # Weighted rankings (ALL = primary; D/W = sub_buckets)
                    for wr in payload.get("weighted_rankings") or []:
                        tf = str(wr.get("timeframe") or "")
                        w_dir = str(wr.get("direction") or "")
                        if w_dir not in {"bullish", "bearish"}:
                            continue
                        side = "long" if w_dir == "bullish" else "avoid"
                        is_all = tf == "ALL"
                        b_key = f"weighted:{tf}:{w_dir}"
                        for it in wr.get("items") or []:
                            sc = float(it.get("weighted_score") or 0.0)
                            recs.append(
                                SignalRecord(
                                    strategy_id="pattern_rankings",
                                    stock_id=str(it["stock_id"]),
                                    signal_date=d_iso,
                                    direction=side,
                                    score=sc if side == "long" else -sc,
                                    bucket=b_key,
                                    include_in_primary=is_all,
                                    include_in_ic=False,  # IC comes from unique stock_summary below
                                )
                            )
                    # Per-pattern sections (sub_buckets only)
                    for sec in payload.get("sections") or []:
                        tf = str(sec.get("timeframe") or "")
                        s_dir = str(sec.get("direction") or "")
                        pid = str(sec.get("pattern_id") or "")
                        if s_dir not in {"bullish", "bearish"} or not pid:
                            continue
                        side = "long" if s_dir == "bullish" else "avoid"
                        b_key = f"pattern:{tf}:{s_dir}:{pid}"
                        for it in sec.get("items") or []:
                            recs.append(
                                SignalRecord(
                                    strategy_id="pattern_rankings",
                                    stock_id=str(it["stock_id"]),
                                    signal_date=d_iso,
                                    direction=side,
                                    score=None,
                                    bucket=b_key,
                                    include_in_primary=False,
                                    include_in_ic=False,
                                )
                            )
                    # Cross-sectional IC from stock_summary (exact 1 score per (sid, date))
                    for sid, s_info in (payload.get("stock_summary") or {}).items():
                        net_sc = float(s_info.get("net_weighted_score") or 0.0)
                        recs.append(
                            SignalRecord(
                                strategy_id="pattern_rankings",
                                stock_id=str(sid),
                                signal_date=d_iso,
                                direction="long",
                                score=net_sc,
                                bucket=None,
                                include_in_primary=False,
                                include_in_ic=True,
                            )
                        )

                results["pattern_rankings"] = _evaluate_signal_records_strategy(
                    "pattern_rankings",
                    recs,
                    [d.isoformat() for d in eval_dates],
                    price_index,
                    horizons=horizons,
                    daily_bench_by_h=daily_bench_by_h,
                    regime_by_date=regime_by_date,
                    pit_caveats=["bearish_patterns_scored_as_zero_cost_avoidance"],
                    use_adjusted=use_adjusted,
                    enable_cross_sectional=True,
                    sampling_stride=stride,
                    total_window_dates=len(eligible_dates),
                )
            bars_by_sid.clear()
            dates_by_sid.clear()
            weekly_runs_by_sid.clear()

    # 7. next_day_pressure
    if "next_day_pressure" in req_set:
        missing_req = [t for t in ("stock_basic", "kline_technical", "institutional_daily") if t not in existing_tables]
        if missing_req:
            results["next_day_pressure"] = _build_unavailable_strategy(
                "next_day_pressure", horizons, f"missing_required_schema:{','.join(missing_req)}",
                pit_caveats=["avoidance_metric_zero_short_costs"], has_cross_sectional=True,
            )
        else:
            # Warmup-inclusive bar depth check (matching branch_classifier.py:411 lookback=5 => >= 4 prior bars)
            kline_ge5: list[date] = []
            for d in all_kline_dates:
                d_iso = d.isoformat()
                has_5 = False
                for sid in price_index.active_sids_by_date.get(d_iso, ()):
                    if sid not in equity_sids:
                        continue
                    ser = price_index.get(sid)
                    if ser is not None and ser.date_to_idx.get(d_iso, -1) >= 4:
                        has_5 = True
                        break
                if has_5:
                    kline_ge5.append(d)
            inst_missing = len(inst_dates) == 0
            active_dates = kline_ge5 if inst_missing else [d for d in kline_ge5 if d in inst_dates]
            if not active_dates:
                results["next_day_pressure"] = _build_unavailable_strategy(
                    "next_day_pressure", horizons, "insufficient_kline_or_institutional_dates",
                    pit_caveats=["avoidance_metric_zero_short_costs"], has_cross_sectional=True,
                )
            else:
                eval_dates, stride = _apply_date_budget(
                    active_dates,
                    window_universe_size,
                    _LIGHT_SCREENER_STOCK_DATE_BUDGET,
                    max_eval_dates,
                    hard_max_dates=_LIGHT_SCREENER_HARD_MAX_DATES,
                    stride_trigger_dates=_SCREENER_STRIDE_TRIGGER_DATES,
                    work_trigger=_SCREENER_WORK_TRIGGER,
                    anchor_pos=flow_anchor_pos,
                    anchor_len=flow_anchor_len,
                )
                recs = []
                for d in eval_dates:
                    d_iso = d.isoformat()
                    items = next_day_pressure_stocks(
                        cached_db,
                        d,
                        min_net_buy=500,
                        min_rise_pct=4.0,
                        min_volume_ratio=1.8,
                        min_close_ratio=0.7,
                        lookback=5,
                        limit=50,
                    )
                    for it in items:
                        sid = str(it["stock_id"])
                        if sid not in equity_sids:
                            continue
                        sc_int = int(it.get("score") or 3)
                        rise_v = float(it.get("rise_pct") or 0.0)
                        is_overheat = it.get("top_trader_name") == "法人過熱"
                        recs.append(
                            SignalRecord(
                                strategy_id="next_day_pressure",
                                stock_id=sid,
                                signal_date=d_iso,
                                direction="avoid",
                                score=float(sc_int) * 100.0 + rise_v,
                                bucket="institutional_overheat" if is_overheat else "price_volume_chase",
                                extra_buckets=(f"score_{sc_int}",),
                                is_proxy=not is_overheat,
                                include_in_primary=True,
                                include_in_ic=True,
                            )
                        )
                caveats = ["avoidance_metric_zero_short_costs"]
                if inst_missing:
                    caveats.append("institutional_daily_missing_price_volume_proxy_only")
                results["next_day_pressure"] = _evaluate_signal_records_strategy(
                    "next_day_pressure",
                    recs,
                    [d.isoformat() for d in eval_dates],
                    price_index,
                    horizons=horizons,
                    daily_bench_by_h=daily_bench_by_h,
                    regime_by_date=regime_by_date,
                    pit_caveats=caveats,
                    use_adjusted=use_adjusted,
                    enable_cross_sectional=True,
                    sampling_stride=stride,
                    total_window_dates=len(active_dates),
                )

    # 8. swing_main
    if "swing_main" in req_set:
        missing_req = [t for t in ("stock_basic", "kline_technical", "institutional_daily", "custodian_shareholders") if t not in existing_tables]
        if missing_req:
            results["swing_main"] = _build_unavailable_strategy(
                "swing_main", horizons, f"missing_required_schema:{','.join(missing_req)}", has_cross_sectional=True
            )
        elif not inst_dates:
            results["swing_main"] = _build_unavailable_strategy(
                "swing_main", horizons, "no_institutional_daily_data", has_cross_sectional=True
            )
        else:
            # Require at least 10 bars of kline history up to d (can include warmup bars!)
            active_dates = []
            for d in all_kline_dates:
                if d not in inst_dates:
                    continue
                d_iso = d.isoformat()
                has_10 = False
                for sid in price_index.active_sids_by_date.get(d_iso, ()):
                    if sid not in equity_sids:
                        continue
                    ser = price_index.get(sid)
                    if ser is not None and ser.date_to_idx.get(d_iso, -1) >= 9:
                        has_10 = True
                        break
                if has_10:
                    active_dates.append(d)
            if not active_dates:
                results["swing_main"] = _build_unavailable_strategy(
                    "swing_main", horizons, "no_overlapping_10bar_kline_and_institutional_dates", has_cross_sectional=True
                )
            else:
                eval_dates, stride = _apply_date_budget(
                    active_dates,
                    window_universe_size,
                    _LIGHT_SCREENER_STOCK_DATE_BUDGET,
                    max_eval_dates,
                    hard_max_dates=_LIGHT_SCREENER_HARD_MAX_DATES,
                    stride_trigger_dates=_SCREENER_STRIDE_TRIGGER_DATES,
                    work_trigger=_SCREENER_WORK_TRIGGER,
                    anchor_pos=flow_anchor_pos,
                    anchor_len=flow_anchor_len,
                )
                recs = []
                for d in eval_dates:
                    d_iso = d.isoformat()
                    items = swing_main_stocks(
                        cached_db,
                        d,
                        lookback=20,
                        min_net=2000,
                        limit=50,
                        strict_recency=True,
                        strict_pit=True,
                    )
                    for it in items:
                        sid = str(it["stock_id"])
                        if sid not in equity_sids:
                            continue
                        cc = it.get("custodian_change")
                        if cc is None:
                            b_key = "custodian_unknown"
                        elif float(cc) <= 0.0:
                            b_key = "custodian_concentrating"
                        else:
                            b_key = "custodian_dispersing"
                        sc = float(it.get("net_10d") or 0.0) + float(it.get("volume_stability") or 0.0) * 1e-3
                        recs.append(
                            SignalRecord(
                                strategy_id="swing_main",
                                stock_id=sid,
                                signal_date=d_iso,
                                direction="long",
                                score=sc,
                                bucket=b_key,
                                include_in_primary=True,
                                include_in_ic=True,
                            )
                        )
                results["swing_main"] = _evaluate_signal_records_strategy(
                    "swing_main",
                    recs,
                    [d.isoformat() for d in eval_dates],
                    price_index,
                    horizons=horizons,
                    daily_bench_by_h=daily_bench_by_h,
                    regime_by_date=regime_by_date,
                    pit_caveats=[],
                    use_adjusted=use_adjusted,
                    enable_cross_sectional=True,
                    sampling_stride=stride,
                    total_window_dates=len(active_dates),
                )

    # 9. key_branch
    if "key_branch" in req_set:
        missing_req = [t for t in ("stock_basic", "kline_technical", "daily_chip") if t not in existing_tables]
        if missing_req:
            results["key_branch"] = _build_unavailable_strategy(
                "key_branch", horizons, f"missing_required_schema:{','.join(missing_req)}", has_cross_sectional=True
            )
        elif not chip_dates:
            results["key_branch"] = _build_unavailable_strategy(
                "key_branch", horizons, "no_daily_chip_data", has_cross_sectional=True
            )
        else:
            active_dates = [d for d in all_kline_dates if d in chip_dates]
            if not active_dates:
                results["key_branch"] = _build_unavailable_strategy(
                    "key_branch", horizons, "no_overlapping_kline_and_daily_chip_dates", has_cross_sectional=True
                )
            else:
                eval_dates, stride = _apply_date_budget(
                    active_dates,
                    window_universe_size,
                    _HEAVY_SCREENER_STOCK_DATE_BUDGET,
                    max_eval_dates,
                    hard_max_dates=_HEAVY_SCREENER_HARD_MAX_DATES,
                    stride_trigger_dates=_SCREENER_STRIDE_TRIGGER_DATES,
                    work_trigger=_SCREENER_WORK_TRIGGER,
                    anchor_pos=flow_anchor_pos,
                    anchor_len=flow_anchor_len,
                )
                recs = []
                for d in eval_dates:
                    d_iso = d.isoformat()
                    items = key_branch_stocks(
                        cached_db,
                        d,
                        lookback=10,
                        min_total_net=50,
                        min_concentration=0.25,
                        limit=80,
                        use_nature_cache=False,
                        strict_recency=True,
                    )
                    for it in items:
                        sid = str(it["stock_id"])
                        if sid not in equity_sids:
                            continue
                        if it.get("next_day_risk"):
                            b_key = "next_day_risk"
                        elif it.get("below_min_total_net") or it.get("below_min_concentration"):
                            b_key = "below_threshold"
                        else:
                            b_key = "clean_branch"
                        recs.append(
                            SignalRecord(
                                strategy_id="key_branch",
                                stock_id=sid,
                                signal_date=d_iso,
                                direction="long",
                                score=float(it.get("key_score") or 0.0),
                                bucket=b_key,
                                include_in_primary=True,
                                include_in_ic=True,
                            )
                        )
                results["key_branch"] = _evaluate_signal_records_strategy(
                    "key_branch",
                    recs,
                    [d.isoformat() for d in eval_dates],
                    price_index,
                    horizons=horizons,
                    daily_bench_by_h=daily_bench_by_h,
                    regime_by_date=regime_by_date,
                    pit_caveats=["branch_nature_cache_disabled_strict_pit_daily_chip_classification"],
                    use_adjusted=use_adjusted,
                    enable_cross_sectional=True,
                    sampling_stride=stride,
                    total_window_dates=len(active_dates),
                )

    # 10 & 11. valuation_engine and entry_signal (aligned grid => ~100% shared valuation_cache[d_iso] hit rate!)
    val_eligible_dates: list[date] = []
    if "valuation_engine" in req_set:
        # Discover earliest eligible fundamental date
        fund_dates: list[date] = []
        if "quarterly_eps" in existing_tables:
            eps_cols = table_columns.get("quarterly_eps", set())
            y_e = "year" if "year" in eps_cols else "NULL"
            q_e = "quarter" if "quarter" in eps_cols else "NULL"
            for r in cached_db.execute(
                text(
                    f"SELECT stock_id, date, {y_e}, {q_e} FROM quarterly_eps "
                    "WHERE date <= :ed AND eps_basic IS NOT NULL "
                    "AND typeof(eps_basic) IN ('integer', 'real') AND eps_basic > 0 AND eps_basic < 9e999"
                ),
                {"ed": end_iso},
            ).fetchall():
                if not r or not r[0] or r[1] is None:
                    continue
                if equity_sids and str(r[0]) not in equity_sids:
                    continue
                cd = _canonical_date_str(r[1])
                if cd is None:
                    continue
                try:
                    d_obj = date.fromisoformat(cd)
                except (ValueError, OverflowError):
                    continue
                yi = _safe_int_or(r[2], d_obj.year)
                default_q = (d_obj.month - 1) // 3 + 1
                qi = _safe_int_or(r[3], default_q)
                if not (1 <= qi <= 4):
                    qi = default_q
                try:
                    avail = max(d_obj, _quarter_available_after(yi, qi))
                except (ValueError, OverflowError):
                    try:
                        avail = max(d_obj, _quarter_available_after(d_obj.year, default_q))
                    except (ValueError, OverflowError):
                        continue
                if avail <= cutoff_end_d:
                    fund_dates.append(avail)
        if "stock_capital_snapshot" in existing_tables and "monthly_revenue" in existing_tables:
            cap_cols = table_columns.get("stock_capital_snapshot", set())
            share_conds: list[str] = []
            if "diluted_shares" in cap_cols:
                share_conds.append(
                    "(typeof(diluted_shares) IN ('integer', 'real') AND diluted_shares > 0 AND diluted_shares < 9e999)"
                )
            if "issued_common_shares" in cap_cols:
                share_conds.append(
                    "(typeof(issued_common_shares) IN ('integer', 'real') AND issued_common_shares > 0 AND issued_common_shares < 9e999)"
                )
            cap_first_by_sid: dict[str, date] = {}
            if share_conds:
                share_clause = " OR ".join(share_conds)
                for r in cached_db.execute(
                    text(
                        f"""
                        SELECT stock_id, date
                        FROM stock_capital_snapshot
                        WHERE date IS NOT NULL
                          AND typeof(date) = 'text'
                          AND date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*'
                          AND date <= :ed_hi
                          AND ({share_clause})
                        """
                    ),
                    {"ed_hi": f"{end_iso}~"},
                ).fetchall():
                    if not r or not r[0] or r[1] is None:
                        continue
                    sid_c = str(r[0])
                    if equity_sids and sid_c not in equity_sids:
                        continue
                    cd = _canonical_date_str(r[1])
                    if cd is None:
                        continue
                    try:
                        d_obj = date.fromisoformat(cd)
                    except (ValueError, OverflowError):
                        continue
                    if d_obj > cutoff_end_d:
                        continue
                    prev_d = cap_first_by_sid.get(sid_c)
                    if prev_d is None or d_obj < prev_d:
                        cap_first_by_sid[sid_c] = d_obj
            if cap_first_by_sid:
                rev_cols = table_columns.get("monthly_revenue", set())
                ry_e = "revenue_year" if "revenue_year" in rev_cols else "NULL"
                rm_e = "revenue_month" if "revenue_month" in rev_cols else "NULL"
                rev_avails_by_sid: dict[str, dict[tuple[int, int], date]] = {}
                for r in cached_db.execute(
                    text(
                        f"""
                        SELECT stock_id, date, {ry_e}, {rm_e}
                        FROM monthly_revenue
                        WHERE date IS NOT NULL AND date <= :ed
                          AND revenue IS NOT NULL
                          AND typeof(revenue) IN ('integer', 'real')
                          AND revenue > 0 AND revenue < 9e999
                        """
                    ),
                    {"ed": end_iso},
                ).fetchall():
                    if not r or not r[0] or r[1] is None:
                        continue
                    sid_r = str(r[0])
                    if sid_r not in cap_first_by_sid:
                        continue
                    cd = _canonical_date_str(r[1])
                    if cd is None:
                        continue
                    try:
                        d_obj = date.fromisoformat(cd)
                    except (ValueError, OverflowError):
                        continue
                    ry = _safe_int_or(r[2], d_obj.year)
                    rm = _safe_int_or(r[3], d_obj.month)
                    if not (1 <= rm <= 12):
                        rm = d_obj.month
                    ym_key = (ry, rm)
                    try:
                        avail = max(d_obj, _revenue_available_after(ry, rm))
                    except (ValueError, OverflowError):
                        try:
                            ym_key = (d_obj.year, d_obj.month)
                            avail = max(d_obj, _revenue_available_after(d_obj.year, d_obj.month))
                        except (ValueError, OverflowError):
                            continue
                    if avail <= cutoff_end_d:
                        ym_map = rev_avails_by_sid.setdefault(sid_r, {})
                        if ym_key not in ym_map or avail < ym_map[ym_key]:
                            ym_map[ym_key] = avail
                for sid_r, ym_map in rev_avails_by_sid.items():
                    if len(ym_map) >= 12:
                        sorted_avails = sorted(ym_map.values())
                        fund_dates.append(max(cap_first_by_sid[sid_r], sorted_avails[11]))
        if fund_dates:
            min_fd = min(fund_dates)
            val_eligible_dates = [d for d in all_kline_dates if d >= min_fd]

    if "valuation_engine" in req_set:
        if not val_eligible_dates:
            results["valuation_engine"] = _build_unavailable_strategy(
                "valuation_engine", horizons, "no_eligible_fundamental_valuation_inputs", has_cross_sectional=True
            )
        else:
            eval_dates, stride = _apply_date_budget(
                val_eligible_dates,
                window_universe_size,
                _VALUATION_ENTRY_STOCK_DATE_BUDGET,
                max_eval_dates,
                hard_max_dates=_VALUATION_ENTRY_HARD_MAX_DATES,
                stride_trigger_dates=_SCREENER_STRIDE_TRIGGER_DATES,
                work_trigger=_SCREENER_WORK_TRIGGER,
                anchor_pos=anchor_pos,
                anchor_len=anchor_len,
            )
            recs = []
            used_theme_cache = False
            valid_statuses = {"ok_own_pe", "ok_peer_pe", "ok_peer_ps", "ok_own_pb", "ok_peer_pb"}
            valid_tiers = set(VALUATION_TIERS)
            for d in eval_dates:
                d_iso = d.isoformat()
                active_sids_d = price_index.active_sids_by_date.get(d_iso, set()) & equity_sids
                if not active_sids_d:
                    continue
                val_map = _get_valuation(d)
                for sid, row in val_map.items():
                    if sid not in active_sids_d:
                        continue
                    tier = str(row.get("valuation_tier") or "")
                    if row.get("status") not in valid_statuses or tier not in valid_tiers:
                        continue
                    if row.get("theme_source") == "stock_theme_cache":
                        used_theme_cache = True
                    fair = row.get("fair_price")
                    px = row.get("current_price")
                    if fair is not None and px is not None and float(px) > 0 and math.isfinite(float(fair)):
                        sc = max(-100.0, min(300.0, (float(fair) / float(px) - 1.0) * 100.0))
                    else:
                        tr = row.get("tier_rank")
                        sc = -float(tr if tr is not None else 2) * 10.0
                    eps_grade = str(row.get("eps_grade") or "無")
                    recs.append(
                        SignalRecord(
                            strategy_id="valuation_engine",
                            stock_id=sid,
                            signal_date=d_iso,
                            direction="long",
                            score=sc,
                            bucket=f"tier:{tier}",
                            extra_buckets=(f"eps_grade:{eps_grade}",),
                            include_in_primary=(tier in {"特價", "便宜"}),
                            include_in_ic=True,
                        )
                    )
            caveats = ["undated_stock_theme_cache"] if (used_theme_cache and has_theme_rows) else []
            results["valuation_engine"] = _evaluate_signal_records_strategy(
                "valuation_engine",
                recs,
                [d.isoformat() for d in eval_dates],
                price_index,
                horizons=horizons,
                daily_bench_by_h=daily_bench_by_h,
                regime_by_date=regime_by_date,
                pit_caveats=caveats,
                use_adjusted=use_adjusted,
                enable_cross_sectional=True,
                sampling_stride=stride,
                total_window_dates=len(val_eligible_dates),
            )

    if "entry_signal" in req_set:
        if "stock_basic" not in existing_tables or "kline_technical" not in existing_tables or not has_ma20_cols:
            results["entry_signal"] = _build_unavailable_strategy(
                "entry_signal", horizons, "missing_required_schema:stock_basic_or_kline_ma20", has_cross_sectional=True
            )
        else:
            # Require at least one stock with >= 2 bars <= d
            entry_eligible: list[date] = []
            for d in all_kline_dates:
                d_iso = d.isoformat()
                for sid in price_index.active_sids_by_date.get(d_iso, ()):
                    if sid not in equity_sids:
                        continue
                    ser = price_index.get(sid)
                    if ser is not None and ser.date_to_idx.get(d_iso, -1) >= 1:
                        entry_eligible.append(d)
                        break
            if not entry_eligible:
                results["entry_signal"] = _build_unavailable_strategy(
                    "entry_signal", horizons, "insufficient_kline_bars_need_2", has_cross_sectional=True
                )
            else:
                eval_dates, stride = _apply_date_budget(
                    entry_eligible,
                    window_universe_size,
                    _VALUATION_ENTRY_STOCK_DATE_BUDGET,
                    max_eval_dates,
                    hard_max_dates=_VALUATION_ENTRY_HARD_MAX_DATES,
                    stride_trigger_dates=_SCREENER_STRIDE_TRIGGER_DATES,
                    work_trigger=_SCREENER_WORK_TRIGGER,
                    anchor_pos=anchor_pos,
                    anchor_len=anchor_len,
                )
                recs = []
                actionable_set = {"分三批建倉", "分兩批建倉", "少量試單"}
                for d in eval_dates:
                    d_iso = d.isoformat()
                    val_map = _get_valuation(d)
                    payload = build_entry_signals(
                        cached_db,
                        as_of=d,
                        limit=5000,
                        strategy_decisions=None,
                        valuation_map=val_map,
                        use_nature_cache=False,
                    )
                    for it in payload.get("items") or []:
                        sid = str(it.get("stock_id") or "")
                        if sid not in equity_sids:
                            continue
                        # CRITICAL: exclude halted/suspended stocks whose last kline bar < d_iso!
                        if str(it.get("as_of") or "")[:10] != d_iso:
                            continue
                        action = str(it.get("action") or "等待回檔／確認")
                        recs.append(
                            SignalRecord(
                                strategy_id="entry_signal",
                                stock_id=sid,
                                signal_date=d_iso,
                                direction="long",
                                score=float(it.get("setup_score") or 0.0),
                                bucket=action,
                                include_in_primary=(action in actionable_set),
                                include_in_ic=True,
                            )
                        )
                caveats = ["strategy_decisions_omitted_base_setup_score_only"]
                if has_theme_rows:
                    caveats.append("undated_stock_theme_cache")
                if not chip_dates or not inst_dates:
                    caveats.append("partial_pillar_coverage")
                results["entry_signal"] = _evaluate_signal_records_strategy(
                    "entry_signal",
                    recs,
                    [d.isoformat() for d in eval_dates],
                    price_index,
                    horizons=horizons,
                    daily_bench_by_h=daily_bench_by_h,
                    regime_by_date=regime_by_date,
                    pit_caveats=caveats,
                    use_adjusted=use_adjusted,
                    enable_cross_sectional=True,
                    sampling_stride=stride,
                    total_window_dates=len(entry_eligible),
                )
    valuation_cache.clear()

    # 12. etf_recommendations (with PIT vectorized market_view injection & 4–6 char ETF pricing!)
    if "etf_recommendations" in req_set:
        if "etf_holdings" not in existing_tables or "etf_basic" not in existing_tables:
            results["etf_recommendations"] = _build_unavailable_strategy(
                "etf_recommendations", horizons, "no_etf_holdings_data", has_cross_sectional=True
            )
        else:
            h_rows = cached_db.execute(
                text(
                    """
                    SELECT DISTINCT h.date, h.etf_id
                    FROM etf_holdings h
                    JOIN etf_basic b ON b.etf_id = h.etf_id
                    WHERE h.date IS NOT NULL AND h.date <= :ed
                    """
                ),
                {"ed": end_iso},
            ).fetchall()
            if not h_rows:
                results["etf_recommendations"] = _build_unavailable_strategy(
                    "etf_recommendations", horizons, "no_etf_holdings_data", has_cross_sectional=True
                )
            else:
                held_etfs = {str(r[1]) for r in h_rows if r and r[1]}
                priced_etfs = {
                    eid
                    for eid in (held_etfs & price_index.stock_ids)
                    if (ser := price_index.get(eid)) is not None and bisect_right(ser.dates, end_iso) > 0
                }
                hold_dates_set: set[date] = set()
                for r in h_rows:
                    if not r or r[0] is None or not r[1] or str(r[1]) not in priced_etfs:
                        continue
                    cd = _canonical_date_str(r[0])
                    if cd is None:
                        continue
                    try:
                        hold_dates_set.add(date.fromisoformat(cd))
                    except (ValueError, OverflowError):
                        continue
                hold_dates = sorted(hold_dates_set)
                if not priced_etfs or not hold_dates:
                    results["etf_recommendations"] = _build_unavailable_strategy(
                        "etf_recommendations", horizons, "no_etf_kline_prices" if not priced_etfs else "no_etf_holdings_data", has_cross_sectional=True
                    )
                else:
                    min_hd = hold_dates[0]
                    try:
                        max_hd = hold_dates[-1] + timedelta(days=3)
                    except OverflowError:
                        max_hd = date.max
                    etf_dates_set: set[date] = set()
                    for eid in priced_etfs:
                        ser = price_index.get(eid)
                        if ser is None:
                            continue
                        for d_iso in ser.dates:
                            try:
                                d_obj = date.fromisoformat(d_iso)
                            except (ValueError, OverflowError):
                                continue
                            if eval_start_d is not None and d_obj < eval_start_d:
                                continue
                            if eval_end_d is not None and d_obj > eval_end_d:
                                continue
                            if min_hd <= d_obj <= max_hd:
                                etf_dates_set.add(d_obj)
                    etf_eligible_dates = sorted(etf_dates_set)
                    if not etf_eligible_dates:
                        results["etf_recommendations"] = _build_unavailable_strategy(
                            "etf_recommendations",
                            horizons,
                            "no_overlapping_etf_holdings_and_kline_dates",
                            has_cross_sectional=True,
                        )
                    else:
                        etf_eval_dates, etf_stride = _apply_date_budget(
                            etf_eligible_dates,
                            max(1, len(priced_etfs)),
                            _LIGHT_SCREENER_STOCK_DATE_BUDGET,
                            max_eval_dates,
                            hard_max_dates=_LIGHT_SCREENER_HARD_MAX_DATES,
                            stride_trigger_dates=_ETF_STRIDE_TRIGGER_DATES,
                            work_trigger=_SCREENER_WORK_TRIGGER,
                        )
                        etf_date_isos = {d.isoformat() for d in etf_eval_dates}
                        pit_mv_by_date = _build_pit_market_view_decisions_for_dates(
                            features, mv_hist, etf_date_isos
                        )
                        recs = []
                        buy_actions = {"優先布局", "分批觀察"}
                        for d in etf_eval_dates:
                            d_iso = d.isoformat()
                            active_on_d = price_index.active_sids_by_date.get(d_iso, set())
                            pit_dec = pit_mv_by_date.get(d_iso, {})
                            payload = etf_recommendations(
                                cached_db,
                                strategy_decisions=pit_dec,
                                strategy_as_of=d_iso,
                                only_active=None,
                                limit=100,
                                as_of=d_iso,
                            )
                            for it in payload.get("items") or []:
                                eid = str(it.get("etf_id") or "")
                                if eid not in active_on_d:
                                    continue
                                action = str(it.get("action") or "資料待補")
                                extra_b = ("active_etf",) if it.get("is_active") else ("passive_etf",)
                                recs.append(
                                    SignalRecord(
                                        strategy_id="etf_recommendations",
                                        stock_id=eid,
                                        signal_date=d_iso,
                                        direction="long",
                                        score=float(it.get("score") or 0.0),
                                        bucket=action,
                                        extra_buckets=extra_b,
                                        include_in_primary=(action in buy_actions),
                                        include_in_ic=True,
                                    )
                                )
                        caveats = ["conservative_equity_sell_tax_0.30pct_applied_actual_tw_etf_tax_0.10pct"]
                        if has_theme_rows:
                            caveats.append("undated_stock_theme_cache")
                        if len(priced_etfs) < len(held_etfs):
                            caveats.append("etf_kline_coverage_partial")
                        if not pit_mv_by_date:
                            caveats.append("no_strategy_market_view_for_etf_constituents")
                        results["etf_recommendations"] = _evaluate_signal_records_strategy(
                            "etf_recommendations",
                            recs,
                            [d.isoformat() for d in etf_eval_dates],
                            price_index,
                            horizons=horizons,
                            daily_bench_by_h=daily_bench_by_h,
                            regime_by_date=regime_by_date,
                            pit_caveats=caveats,
                            use_adjusted=use_adjusted,
                            enable_cross_sectional=True,
                            sampling_stride=etf_stride,
                            total_window_dates=len(etf_eligible_dates),
                        )

    cached_db.clear()
    return results


# ---------------------------------------------------------------------------
# Markdown Report Generator
# ---------------------------------------------------------------------------


def _fmt_num(val: Any, suffix: str = "", digits: int = 3) -> str:
    if val is None:
        return "—"
    if isinstance(val, bool):
        return "PASS" if val else "FAIL"
    try:
        f = float(val)
    except (TypeError, ValueError):
        return str(val)
    if not math.isfinite(f):
        return "—"
    return f"{f:.{digits}f}{suffix}"


def render_regression_markdown(report: dict[str, Any]) -> str:
    """Render a deterministic UTF-8 Markdown summary of a strategy-regression-v1 report."""
    lines: list[str] = []
    lines.append("# Multi-Strategy Historical Regression Report")
    lines.append("")
    lines.append(f"- **Schema Version**: `{report.get('schema_version')}`")
    lines.append(f"- **Generated At**: `{report.get('generated_at')}`")
    lines.append(f"- **As Of**: `{report.get('as_of')}`")
    ev = report.get("evaluation_window") or {}
    lines.append(
        f"- **Evaluation Window**: `{ev.get('start_date')}` to `{ev.get('end_date')}` "
        f"(Market 4-digit stocks: `{ev.get('market_stock_count', 0)}`, "
        f"include_adjusted: `{ev.get('include_adjusted', False)}`)"
    )
    lines.append(
        f"- **Read-Only Integrity**: `database_unchanged={report.get('database_unchanged')}` "
        f"(SHA-256: `{str(report.get('database_sha256_before') or '')[:16]}...`)"
    )
    lines.append("")

    # Table Coverage
    lines.append("## 1. Database Table Coverage & Horizon Asymmetry")
    lines.append("")
    lines.append("| Table | Rows | Distinct Stocks | Date Count | First Date | Last Date |")
    lines.append("|---|---:|---:|---:|---|---|")
    for tbl, info in (report.get("coverage") or {}).items():
        lines.append(
            f"| `{tbl}` | {info.get('rows', 0)} | {info.get('distinct_stocks', 0)} | "
            f"{info.get('date_count', 0)} | {info.get('first_date') or '—'} | {info.get('last_date') or '—'} |"
        )
    lines.append("")

    # Methodology
    meth = report.get("methodology") or {}
    lines.append("## 2. Methodology & Point-in-Time Guardrails")
    lines.append("")
    lines.append(
        f"- **Entry Timing**: `{meth.get('entry_timing')}`; "
        f"**Costs**: buy `{meth.get('buy_commission_pct')}%` + sell `{meth.get('sell_commission_pct')}%` "
        f"+ tax `{meth.get('sell_tax_pct')}%` + slippage `{meth.get('slippage_bps_per_side')} bps/side`; "
        f"**Cost Stress**: `+{meth.get('stress_cost_pct')}%` (long trades only; zero short costs on avoidance)."
    )
    lines.append(f"- **Horizons**: `{meth.get('horizons')}`")
    if meth.get("adjusted_data_status"):
        lines.append(f"- **Adjusted Price Status**: `{meth.get('adjusted_data_status')}`")
    for rule_k, rule_v in (meth.get("pit_rules") or {}).items():
        lines.append(f"- **{rule_k}**: `{rule_v}`")
    lines.append("")

    # Benchmark
    bench = report.get("benchmark") or {}
    lines.append("## 3. Equal-Weight Liquid Universe Benchmark")
    lines.append("")
    lines.append(f"- **Universe Rule**: `{bench.get('universe_rule')}`")
    lines.append("")
    lines.append("| Horizon | Dates | Avg Universe | Avg Return % | Median % | Win Rate % | 1d C2C % | 1d Gap % | 1d O2C % |")
    lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|")
    for hk, hinfo in (bench.get("horizons") or {}).items():
        lines.append(
            f"| `{hk}` | {hinfo.get('date_count', 0)} | {_fmt_num(hinfo.get('avg_universe_size'), '', 1)} | "
            f"{_fmt_num(hinfo.get('avg_return_pct'), '%', 3)} | {_fmt_num(hinfo.get('median_return_pct'), '%', 3)} | "
            f"{_fmt_num(hinfo.get('win_rate_pct'), '%', 2)} | {_fmt_num(hinfo.get('close_to_close_pct'), '%', 3)} | "
            f"{_fmt_num(hinfo.get('overnight_gap_pct'), '%', 3)} | {_fmt_num(hinfo.get('open_to_close_pct'), '%', 3)} |"
        )
    lines.append("")

    # Master Comparison Table
    lines.append("## 4. Strategy Comparison Summary")
    lines.append("")
    lines.append(
        "| Strategy ID | Dir | Status | Signals | 1d C2C Hit% | 1d Net% | 5d Net% | 5d Excess% | "
        "5d PF | 5d t-stat | 5d Sleeve MDD% | 5d Sharpe | Stress | 20d Net% | RankIC | Turnover% |"
    )
    lines.append("|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|---:|---:|")
    strategies = report.get("strategies") or {}
    for sid, sdata in strategies.items():
        hz = sdata.get("horizons") or {}
        h1 = hz.get("1d") or {}
        h5 = hz.get("5d") or {}
        h20 = hz.get("20d") or {}
        cs = sdata.get("cross_sectional") or {}
        pdg = sdata.get("portfolio_diagnostics") or {}
        dw = sdata.get("data_window") or {}
        lines.append(
            f"| `{sid}` | {sdata.get('direction')} | {sdata.get('status')} | {dw.get('signal_count', 0)} | "
            f"{_fmt_num(h1.get('close_to_close_hit_rate_pct'), '%', 2)} | {_fmt_num(h1.get('avg_net_return_pct'), '%', 3)} | "
            f"{_fmt_num(h5.get('avg_net_return_pct'), '%', 3)} | {_fmt_num(h5.get('excess_return_pct'), '%', 3)} | "
            f"{_fmt_num(h5.get('profit_factor'), '', 3)} | {_fmt_num(h5.get('daily_t_stat'), '', 3)} | "
            f"{_fmt_num(h5.get('sleeve_max_drawdown_pct'), '%', 3)} | {_fmt_num(h5.get('annualized_sharpe'), '', 3)} | "
            f"{_fmt_num(h5.get('stress_pass'))} | {_fmt_num(h20.get('avg_net_return_pct'), '%', 3)} | "
            f"{_fmt_num(cs.get('spearman_rank_ic'), '', 4)} | {_fmt_num(pdg.get('turnover_pct'), '%', 2)} |"
        )
    lines.append("")

    # Per-strategy detailed breakdown
    lines.append("## 5. Per-Strategy Detailed Diagnostics")
    lines.append("")
    for sid, sdata in strategies.items():
        lines.append(f"### `{sid}` — {sdata.get('display_name', '')}")
        dw = sdata.get("data_window") or {}
        sk = sdata.get("skipped_counts") or {}
        pdg = sdata.get("portfolio_diagnostics") or {}
        lines.append(
            f"- **Status**: `{sdata.get('status')}` | **Direction**: `{sdata.get('direction')}` | "
            f"**Category**: `{sdata.get('category')}`"
            + (f" | **Reason**: `{sdata.get('reason')}`" if sdata.get("reason") else "")
        )
        lines.append(
            f"- **Window**: `{dw.get('first_date')}` to `{dw.get('last_date')}` "
            f"(`{dw.get('evaluated_dates', 0)}` dates, `{dw.get('signal_count', 0)}` signals, "
            f"`{dw.get('distinct_stocks', 0)}` stocks, proxy share `{dw.get('proxy_share_pct', 0.0)}%`)"
        )
        lines.append(
            f"- **Skipped / Lockout Diagnostics**: limit_locked=`{sk.get('limit_locked', 0)}`, "
            f"exit_limit_down_locked=`{sk.get('exit_limit_down_locked', 0)}`, "
            f"insufficient_future=`{sk.get('insufficient_future', 0)}`, "
            f"discontinuity_quarantine=`{sk.get('discontinuity_quarantine', 0)}`, "
            f"invalid_entry=`{sk.get('invalid_entry', 0)}`"
        )
        lines.append(
            f"- **Portfolio**: avg_daily_picks=`{_fmt_num(pdg.get('avg_daily_picks'), '', 2)}`, "
            f"max_daily_picks=`{pdg.get('max_daily_picks', 0)}`, "
            f"turnover=`{_fmt_num(pdg.get('turnover_pct'), '%', 2)}`, "
            f"positive_years=`{sdata.get('positive_years', 0)}/{sdata.get('years_tested', 0)}`"
        )
        caveats = dw.get("pit_caveats") or []
        if caveats:
            lines.append(f"- **PIT Caveats**: {', '.join(f'`{c}`' for c in caveats)}")
        lines.append("")
        lines.append("| Horizon | N | Win% | Gross% | Net% | Bench% | Excess% | PF | t-stat | Sleeve MDD% | Sharpe | Sortino | Stress |")
        lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|")
        for hk, hinfo in (sdata.get("horizons") or {}).items():
            lines.append(
                f"| `{hk}` | {hinfo.get('sample_count', 0)} | {_fmt_num(hinfo.get('win_rate_pct'), '%', 2)} | "
                f"{_fmt_num(hinfo.get('avg_gross_return_pct'), '%', 3)} | {_fmt_num(hinfo.get('avg_net_return_pct'), '%', 3)} | "
                f"{_fmt_num(hinfo.get('benchmark_return_pct'), '%', 3)} | {_fmt_num(hinfo.get('excess_return_pct'), '%', 3)} | "
                f"{_fmt_num(hinfo.get('profit_factor'), '', 3)} | {_fmt_num(hinfo.get('daily_t_stat'), '', 3)} | "
                f"{_fmt_num(hinfo.get('sleeve_max_drawdown_pct'), '%', 3)} | {_fmt_num(hinfo.get('annualized_sharpe'), '', 3)} | "
                f"{_fmt_num(hinfo.get('annualized_sortino'), '', 3)} | {_fmt_num(hinfo.get('stress_pass'))} |"
            )
        mm = sdata.get("managed_metrics")
        if isinstance(mm, dict):
            lines.append("")
            lines.append(
                f"- **Managed Exit** (`{mm.get('selection_mode', 'managed')}`): "
                f"N=`{mm.get('sample_count', 0)}`, Net=`{_fmt_num(mm.get('avg_net_return_pct'), '%', 3)}`, "
                f"PF=`{_fmt_num(mm.get('profit_factor'), '', 3)}`, t=`{_fmt_num(mm.get('daily_t_stat'), '', 3)}`, "
                f"MDD=`{_fmt_num(mm.get('sleeve_max_drawdown_pct'), '%', 3)}`, "
                f"Hold=`{_fmt_num(mm.get('avg_holding_days'), 'd', 2)}`, Stress=`{_fmt_num(mm.get('stress_pass'))}`"
            )
        cs = sdata.get("cross_sectional")
        if isinstance(cs, dict):
            lines.append("")
            lines.append(
                f"- **Cross-Sectional (`{cs.get('primary_horizon')}`)**: "
                f"Pearson IC=`{_fmt_num(cs.get('pearson_ic'), '', 4)}`, "
                f"Spearman RankIC=`{_fmt_num(cs.get('spearman_rank_ic'), '', 4)}`, "
                f"IC-IR=`{_fmt_num(cs.get('ic_ir'), '', 4)}`, "
                f"Top Q=`{_fmt_num(cs.get('top_quintile_return_pct'), '%', 3)}`, "
                f"Bottom Q=`{_fmt_num(cs.get('bottom_quintile_return_pct'), '%', 3)}`, "
                f"Spread=`{_fmt_num(cs.get('top_bottom_spread_pct'), '%', 3)}`"
            )
        lines.append("")

    # Strategy Lab Variants table
    variants = report.get("strategy_lab_variants") or []
    if variants:
        lines.append("## 6. Strategy Lab Variants Breakdown")
        lines.append("")
        lines.append("| Variant ID | Family | Dir | Policy | N (Managed) | Managed Net% | Managed PF | 5d Net% | 20d Net% | Stress |")
        lines.append("|---|---|---|---|---:|---:|---:|---:|---:|---|")
        for v in variants:
            mm = v.get("managed_metrics") or {}
            hz = v.get("horizons") or {}
            lines.append(
                f"| `{v.get('variant_id')}` | `{v.get('family')}` | {v.get('direction')} | `{v.get('exit_policy')}` | "
                f"{mm.get('sample_count', 0)} | {_fmt_num(mm.get('avg_net_return_pct'), '%', 3)} | "
                f"{_fmt_num(mm.get('profit_factor'), '', 3)} | {_fmt_num((hz.get('5d') or {}).get('avg_net_return_pct'), '%', 3)} | "
                f"{_fmt_num((hz.get('20d') or {}).get('avg_net_return_pct'), '%', 3)} | {_fmt_num(mm.get('stress_pass'))} |"
            )
        lines.append("")

    # Optional Adjusted Comparison
    adj_cmp = report.get("adjusted_comparison")
    if isinstance(adj_cmp, dict):
        lines.append("## 7. Ex-Dividend / Split Adjusted Price Sensitivity")
        lines.append("")
        lines.append(f"- **Status**: `{adj_cmp.get('status')}` (available=`{adj_cmp.get('available')}`)")
        if adj_cmp.get("reason"):
            lines.append(f"- **Reason**: `{adj_cmp.get('reason')}`")
        if adj_cmp.get("available"):
            lines.append(
                f"- **Coverage**: adjusted_stocks=`{adj_cmp.get('adjusted_stocks', 0)}`, "
                f"unadjusted_stocks=`{adj_cmp.get('unadjusted_stocks', 0)}`, "
                f"dividend_events=`{adj_cmp.get('dividend_events', 0)}`, "
                f"split_events=`{adj_cmp.get('split_events', 0)}`"
            )
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


# ---------------------------------------------------------------------------
# Main Public Entrypoint
# ---------------------------------------------------------------------------


def run_full_strategy_regression(
    database_path: str | Path,
    *,
    as_of: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    strategies: list[str] | None = None,
    horizons: tuple[int, ...] = (1, 3, 5, 10, 20),
    min_stock_count: int = 0,
    include_adjusted: bool = False,
    max_eval_dates: int | None = None,
) -> dict[str, Any]:
    """Run strictly read-only PIT historical regression across requested canonical strategies."""
    # 1. Upfront argument validation (fail fast before touching SQLite)
    db_path = Path(database_path).expanduser().resolve()
    if not db_path.is_file():
        raise FileNotFoundError(f"SQLite database does not exist: {db_path}")

    if isinstance(min_stock_count, bool) or not isinstance(min_stock_count, int) or min_stock_count < 0:
        raise ValueError(f"min_stock_count must be a non-negative integer, got {min_stock_count!r}")

    if max_eval_dates is not None and (
        isinstance(max_eval_dates, bool) or not isinstance(max_eval_dates, int) or max_eval_dates < 1
    ):
        raise ValueError(f"max_eval_dates must be a positive integer or None, got {max_eval_dates!r}")

    horizons_clean: list[int] = []
    if not horizons:
        raise ValueError("horizons must be a non-empty sequence of positive integers")
    for h_raw in horizons:
        if isinstance(h_raw, bool) or not isinstance(h_raw, int) or h_raw <= 0:
            raise ValueError(f"Invalid horizon value {h_raw!r}: expected positive integer")
        if h_raw not in horizons_clean:
            horizons_clean.append(h_raw)
    horizons_tuple = tuple(sorted(horizons_clean))

    if strategies is not None:
        if isinstance(strategies, str):
            raw_list = [part.strip() for part in strategies.split(",") if part.strip()]
        else:
            raw_list = [str(s).strip() for s in strategies if str(s).strip()]
        if not raw_list:
            raise ValueError(
                f"strategies must not be empty. Valid canonical IDs: {', '.join(CANONICAL_STRATEGY_IDS)}"
            )
        dedup_strats = list(dict.fromkeys(raw_list))
        valid_set = set(CANONICAL_STRATEGY_IDS)
        unknown = [s for s in dedup_strats if s not in valid_set]
        if unknown:
            raise ValueError(
                f"Unknown strategy ID(s): {', '.join(unknown)}. "
                f"Valid canonical IDs: {', '.join(CANONICAL_STRATEGY_IDS)}"
            )
        requested_strategies = dedup_strats
    else:
        requested_strategies = list(CANONICAL_STRATEGY_IDS)

    as_of_d = _parse_strict_iso_date(as_of, "as_of")
    start_d = _parse_strict_iso_date(start_date, "start_date")
    end_d = _parse_strict_iso_date(end_date, "end_date")
    if start_d is not None and end_d is not None and end_d < start_d:
        raise ValueError(f"end_date ({end_d.isoformat()}) cannot be earlier than start_date ({start_d.isoformat()})")
    if start_d is not None and as_of_d is not None and as_of_d < start_d:
        raise ValueError(f"as_of ({as_of_d.isoformat()}) cannot be earlier than start_date ({start_d.isoformat()})")

    # 2. Pre-run tri-file SHA-256 snapshot
    wal_path = db_path.with_name(f"{db_path.name}-wal")
    has_nonempty_wal = wal_path.is_file() and wal_path.stat().st_size > 0
    open_mode = (
        "mode=ro + PRAGMA query_only=ON"
        if has_nonempty_wal
        else "mode=ro&immutable=1 + PRAGMA query_only=ON"
    )
    hashes_before = _snapshot_sqlite_hashes(db_path)

    engine = create_read_only_engine(db_path)
    try:
        with Session(engine) as db:
            q_only = db.execute(text("PRAGMA query_only")).scalar_one()
            if int(q_only or 0) != 1:
                raise RuntimeError("SQLite session is not in PRAGMA query_only=ON mode")

            existing_tables, table_columns = _inspect_schema(db)

            # Resolve effective as_of from kline_technical when omitted (skipping corrupt/invalid dates & text/inf rows)
            if as_of_d is None and "kline_technical" in existing_tables:
                date_rows = db.execute(
                    text(
                        """
                        SELECT DISTINCT date FROM kline_technical
                        WHERE open IS NOT NULL AND high IS NOT NULL AND low IS NOT NULL AND close IS NOT NULL
                          AND typeof(open) IN ('integer', 'real') AND typeof(high) IN ('integer', 'real')
                          AND typeof(low) IN ('integer', 'real') AND typeof(close) IN ('integer', 'real')
                          AND typeof(volume) IN ('integer', 'real')
                          AND open > 0 AND open < 9e999 AND high > 0 AND high < 9e999
                          AND low > 0 AND low < 9e999 AND close > 0 AND close < 9e999
                          AND volume IS NOT NULL AND volume > 0 AND volume < 9e999
                          AND date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*'
                        ORDER BY date DESC
                        """
                    )
                ).fetchall()
                for row in date_rows:
                    if not row or row[0] is None:
                        continue
                    cd = _canonical_date_str(row[0])
                    if cd is None:
                        continue
                    try:
                        as_of_d = date.fromisoformat(cd)
                        break
                    except (ValueError, OverflowError):
                        continue

            effective_end_d: date | None
            if end_d is not None and as_of_d is not None:
                effective_end_d = min(end_d, as_of_d)
            else:
                effective_end_d = end_d or as_of_d

            if start_d is not None and effective_end_d is not None and effective_end_d < start_d:
                raise ValueError(
                    f"Effective end_date ({effective_end_d.isoformat()}) is earlier than start_date ({start_d.isoformat()})"
                )

            # Market 4-digit stock count for --min-stock-count guard
            market_stock_count = 0
            if "kline_technical" in existing_tables and "stock_basic" in existing_tables and as_of_d is not None:
                cnt_row = db.execute(
                    text(
                        """
                        SELECT COUNT(DISTINCT k.stock_id)
                        FROM kline_technical k
                        JOIN stock_basic s ON s.stock_id = k.stock_id
                        WHERE k.date <= :ed
                          AND LENGTH(k.stock_id) = 4 AND k.stock_id GLOB '[0-9][0-9][0-9][0-9]'
                          AND k.open IS NOT NULL AND k.high IS NOT NULL AND k.low IS NOT NULL AND k.close IS NOT NULL
                          AND typeof(k.open) IN ('integer', 'real') AND typeof(k.high) IN ('integer', 'real')
                          AND typeof(k.low) IN ('integer', 'real') AND typeof(k.close) IN ('integer', 'real')
                          AND typeof(k.volume) IN ('integer', 'real')
                          AND k.open > 0 AND k.open < 9e999 AND k.high > 0 AND k.high < 9e999
                          AND k.low > 0 AND k.low < 9e999 AND k.close > 0 AND k.close < 9e999
                          AND k.volume IS NOT NULL AND k.volume > 0 AND k.volume < 9e999
                        """
                    ),
                    {"ed": as_of_d.isoformat()},
                ).fetchone()
                market_stock_count = int(cnt_row[0] or 0) if cnt_row else 0
            if market_stock_count < min_stock_count:
                raise RuntimeError(
                    f"market_stock_count ({market_stock_count}) is below required min_stock_count ({min_stock_count})"
                )

            coverage = _collect_coverage(db, existing_tables, table_columns, as_of_d)

            if as_of_d is None:
                # Empty database with min_stock_count == 0
                benchmark_dict = {
                    "universe_rule": "tw_4digit_liquid_volume_ge_500_non_discontinuous_non_limit_locked_open_next_open_gross",
                    "horizons": {
                        f"{h}d": {
                            "date_count": 0,
                            "avg_universe_size": None,
                            "avg_return_pct": None,
                            "median_return_pct": None,
                            "win_rate_pct": None,
                            **(
                                {
                                    "close_to_close_pct": None,
                                    "overnight_gap_pct": None,
                                    "open_to_close_pct": None,
                                }
                                if h == 1
                                else {}
                            ),
                        }
                        for h in horizons_tuple
                    },
                }
                strategies_out = {
                    sid: _build_unavailable_strategy(
                        sid,
                        horizons_tuple,
                        "no_kline_data",
                        has_cross_sectional=(sid not in STRATEGY_LAB_FAMILY_IDS),
                    )
                    for sid in requested_strategies
                }
                variants_out: list[dict[str, Any]] = []
                adj_meta: dict[str, Any] = (
                    {
                        "requested": True,
                        "available": False,
                        "status": "unavailable",
                        "reason": "no_kline_data",
                    }
                    if include_adjusted
                    else {"requested": False, "available": False, "status": "not_requested"}
                )
                effective_start_iso = start_d.isoformat() if start_d else None
                effective_end_iso = effective_end_d.isoformat() if effective_end_d else None
                adj_comparison: dict[str, Any] | None = adj_meta if include_adjusted else None
            else:
                warmup_days = (
                    PATTERN_RANKINGS_WARMUP_CALENDAR_DAYS
                    if "pattern_rankings" in requested_strategies
                    else WARMUP_CALENDAR_DAYS
                )
                price_index, eq_raw_df, equity_sids, adj_meta = _load_kline_and_price_index(
                    db,
                    existing_tables,
                    table_columns,
                    as_of=as_of_d,
                    start_date=start_d,
                    include_adjusted=include_adjusted,
                    warmup_calendar_days=warmup_days,
                )
                use_adj = bool(include_adjusted and adj_meta.get("available"))

                if not eq_raw_df.empty:
                    features, market_df = strategy_lab.build_kline_features(eq_raw_df, as_of=as_of_d)
                else:
                    features = pd.DataFrame()
                    market_df = pd.DataFrame()

                regime_by_date: dict[str, str] = {}
                if not market_df.empty and "date" in market_df.columns and "regime" in market_df.columns:
                    for dt_v, reg_v in zip(market_df["date"].tolist(), market_df["regime"].tolist()):
                        cd = _canonical_date_str(dt_v)
                        if cd is not None:
                            regime_by_date[cd] = str(reg_v or "unknown")

                effective_start_iso = start_d.isoformat() if start_d is not None else (
                    price_index.all_dates_iso[0] if price_index.all_dates_iso else None
                )
                effective_end_iso = effective_end_d.isoformat() if effective_end_d is not None else as_of_d.isoformat()

                benchmark_dict, daily_bench_by_h = compute_equal_weight_benchmark(
                    price_index,
                    equity_sids,
                    eval_start_iso=effective_start_iso,
                    eval_end_iso=effective_end_iso,
                    horizons=horizons_tuple,
                    use_adjusted=use_adj,
                )

                adj_comparison = None
                if include_adjusted:
                    adj_comparison = dict(adj_meta)
                    if use_adj:
                        raw_bench, _ = compute_equal_weight_benchmark(
                            price_index,
                            equity_sids,
                            eval_start_iso=effective_start_iso,
                            eval_end_iso=effective_end_iso,
                            horizons=horizons_tuple,
                            use_adjusted=False,
                        )
                        bench_deltas: dict[str, dict[str, Any]] = {}
                        for h in horizons_tuple:
                            hk = f"{h}d"
                            r_val = (raw_bench["horizons"].get(hk) or {}).get("avg_return_pct")
                            a_val = (benchmark_dict["horizons"].get(hk) or {}).get("avg_return_pct")
                            bench_deltas[hk] = {
                                "raw_avg_return_pct": r_val,
                                "adjusted_avg_return_pct": a_val,
                                "delta_pct": _clean_float(a_val - r_val, 3)
                                if r_val is not None and a_val is not None
                                else None,
                            }
                        adj_comparison["benchmark_raw_vs_adjusted"] = bench_deltas

                # Partition requested strategies
                req_sl_families = [
                    sid.split(":", 1)[1] for sid in requested_strategies if sid in STRATEGY_LAB_FAMILY_IDS
                ]
                want_mv = STRATEGY_LAB_MARKET_VIEW_ID in requested_strategies
                req_screeners = [sid for sid in requested_strategies if sid in SCREENER_STRATEGY_IDS]
                need_mv_hist = want_mv or ("etf_recommendations" in req_screeners)

                mv_hist = compute_market_view_history(features) if need_mv_hist else {}

                sl_results, variants_out = _evaluate_strategy_lab_families(
                    features,
                    price_index,
                    requested_families=req_sl_families,
                    eval_start_iso=effective_start_iso,
                    eval_end_iso=effective_end_iso,
                    horizons=horizons_tuple,
                    daily_bench_by_h=daily_bench_by_h,
                    use_adjusted=use_adj,
                )

                mv_result = (
                    _evaluate_market_view_strategy(
                        features,
                        mv_hist,
                        price_index,
                        eval_start_iso=effective_start_iso,
                        eval_end_iso=effective_end_iso,
                        horizons=horizons_tuple,
                        daily_bench_by_h=daily_bench_by_h,
                        use_adjusted=use_adj,
                    )
                    if want_mv
                    else None
                )

                screener_results = _evaluate_all_screeners(
                    db,
                    existing_tables,
                    table_columns,
                    req_screeners,
                    price_index,
                    equity_sids,
                    features,
                    mv_hist,
                    eval_start_d=start_d,
                    eval_end_d=effective_end_d,
                    horizons=horizons_tuple,
                    daily_bench_by_h=daily_bench_by_h,
                    regime_by_date=regime_by_date,
                    use_adjusted=use_adj,
                    max_eval_dates=max_eval_dates,
                )

                strategies_out = {}
                for sid in requested_strategies:
                    if sid in sl_results:
                        strategies_out[sid] = sl_results[sid]
                    elif sid == STRATEGY_LAB_MARKET_VIEW_ID and mv_result is not None:
                        strategies_out[sid] = mv_result
                    elif sid in screener_results:
                        strategies_out[sid] = screener_results[sid]

            methodology = {
                "buy_commission_pct": BUY_COMMISSION_PCT,
                "sell_commission_pct": SELL_COMMISSION_PCT,
                "sell_tax_pct": SELL_TAX_PCT,
                "slippage_bps_per_side": SLIPPAGE_BPS_PER_SIDE,
                "round_trip_explicit_cost_pct": ROUND_TRIP_COST_PCT,
                "stress_cost_pct": ADDITIONAL_STRESS_COST_PCT,
                "entry_timing": "next_trading_day_open",
                "horizons": list(horizons_tuple),
                "adjusted_data_status": adj_meta.get("status", "not_requested"),
                "pit_rules": {
                    "monthly_revenue_filing_lag": "as_of >= 10th of M+1",
                    "quarterly_eps_filing_lag": "Q1 May 15 / Q2 Aug 14 / Q3 Nov 14 / Q4 Mar 31 of Y+1",
                    "tdcc_release_lag": "custodian_shareholders.date < as_of",
                    "strict_recency": True,
                    "branch_nature_cache": "disabled (use_nature_cache=False)",
                    "valuation_pit": "in-memory evaluate_valuation_pit (monthly_pe.ym < YYYY-MM)",
                    "pattern_ranker_pit": "in-memory compute_pattern_rankings_pit (kline <= as_of)",
                    "discontinuity_quarantine": "calendar_gap > 14d or abs(raw_return_pct) > 35.0%",
                    "limit_up_open_skip": "long entry open >= prev_close * 1.095 and high == low",
                    "exit_limit_down_lock_tracking": "tracked without censoring returns",
                    "avoidance_cost_policy": "zero fabricated short costs",
                },
            }

            report: dict[str, Any] = {
                "schema_version": SCHEMA_VERSION,
                "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "as_of": as_of_d.isoformat() if as_of_d is not None else None,
                "database_sha256_before": hashes_before["db"],
                "database_sha256_after": None,
                "database_unchanged": False,
                "database_integrity": None,
                "evaluation_window": {
                    "start_date": effective_start_iso,
                    "end_date": effective_end_iso,
                    "market_stock_count": market_stock_count,
                    "requested_strategies": list(requested_strategies) if strategies is not None else None,
                    "include_adjusted": bool(include_adjusted),
                },
                "coverage": coverage,
                "methodology": methodology,
                "benchmark": benchmark_dict,
                "strategies": strategies_out,
                "strategy_lab_variants": variants_out,
                "adjusted_comparison": adj_comparison,
            }
    finally:
        engine.dispose()

    # 3. Post-dispose tri-file SHA-256 mutation guard
    hashes_after = _snapshot_sqlite_hashes(db_path)
    db_unchanged = hashes_before["db"] == hashes_after["db"]
    wal_unchanged = hashes_before["wal"] == hashes_after["wal"]
    shm_unchanged = hashes_before["shm"] == hashes_after["shm"]
    if has_nonempty_wal:
        database_unchanged = db_unchanged and wal_unchanged
    else:
        database_unchanged = db_unchanged and wal_unchanged and shm_unchanged

    report["database_sha256_after"] = hashes_after["db"]
    report["database_unchanged"] = bool(database_unchanged)
    report["database_integrity"] = {
        "open_mode": open_mode,
        "has_nonempty_wal": has_nonempty_wal,
        "wal_sha256_before": hashes_before["wal"],
        "wal_sha256_after": hashes_after["wal"],
        "shm_sha256_before": hashes_before["shm"],
        "shm_sha256_after": hashes_after["shm"],
        "wal_unchanged": wal_unchanged,
        "shm_unchanged": shm_unchanged,
    }
    if not database_unchanged:
        raise RuntimeError(
            "Read-only strategy regression detected SQLite database or sidecar mutation "
            f"(db_unchanged={db_unchanged}, wal_unchanged={wal_unchanged}, shm_unchanged={shm_unchanged})"
        )

    return _sanitize_json(report)
