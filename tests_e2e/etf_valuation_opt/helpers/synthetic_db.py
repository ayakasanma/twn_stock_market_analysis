"""Deterministic isolated SQLite builders for ETF & Valuation Optimization E2E tests.

Architecture & Guardrails:
- Python 3.11-compatible; stdlib + SQLAlchemy + public backend schema initializers only.
- Strict 3-layer schema creation (ORM Base.metadata.create_all -> db_migrations.run_migrations
  -> service-lazy tables) so `stock_theme_cache` and `strategy_lab_snapshot` always exist.
- Never touches repo-root `chip_strategy.db` or `backend.database.SessionLocal`.
- Exact Taiwan market units:
  * `kline_technical.volume`: board lots (張), strictly > 0 for valid bars
  * `etf_holdings.shares`: shares (股)
  * `monthly_revenue.revenue`: NT$ thousands
- Process-local prototype caching in a temp directory cleaned via `atexit`; every test
  receives its own independent file copy inside its own `TemporaryDirectory`.
"""
from __future__ import annotations

import atexit
import json
import math
import shutil
import sqlite3
import tempfile
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterator

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool


TWSE_ETF_DIVIDEND_URL = "https://wwwc.twse.com.tw/zh/ETFortune-institute/dividendList"
DIVIDEND_SOURCE_KEY = "twse_etfortune_dividend"

_CACHE_ROOT: Path | None = None
_ETF_PROTOTYPE_CACHE: dict[tuple[Any, ...], tuple[Path, dict[str, Any]]] = {}
_VAL_PROTOTYPE_CACHE: dict[tuple[Any, ...], tuple[Path, dict[str, Any]]] = {}


def _cleanup_cache() -> None:
    global _CACHE_ROOT
    if _CACHE_ROOT is not None and _CACHE_ROOT.exists():
        shutil.rmtree(_CACHE_ROOT, ignore_errors=True)
        _CACHE_ROOT = None


atexit.register(_cleanup_cache)


def _get_cache_root() -> Path:
    global _CACHE_ROOT
    if _CACHE_ROOT is None or not _CACHE_ROOT.exists():
        _CACHE_ROOT = Path(tempfile.mkdtemp(prefix="e2e_etf_val_proto_"))
    return _CACHE_ROOT


# ---------------------------------------------------------------------------
# Strict 3-Layer Schema Initialization & Session Helpers
# ---------------------------------------------------------------------------

def init_schema_on_engine(engine: Engine) -> None:
    """Create all repository tables using strict 3-layer public initializers."""
    import backend.models  # noqa: F401 - registers ORM models on Base.metadata
    from backend.database import Base
    from backend.services.db_migrations import run_migrations
    from backend.services.financial_loader import ensure_financial_tables
    from backend.services.pattern_backtester import ensure_pattern_backtest_tables
    from backend.services.pattern_ranker import ensure_pattern_rank_tables
    from backend.services.strategy_lab import ensure_strategy_lab_table

    # Layer 1 MUST precede Layer 2 so db_migrations sees stock_basic and creates stock_theme_cache.
    Base.metadata.create_all(bind=engine)
    # Layer 2: Migrations
    run_migrations(engine)
    # Layer 3: Service-lazy tables
    SessionMaker = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    db = SessionMaker()
    try:
        ensure_financial_tables(db)
        ensure_pattern_rank_tables(db)
        ensure_pattern_backtest_tables(db)
        ensure_strategy_lab_table(db)
    finally:
        db.close()


def initialize_db_file(db_path: Path) -> None:
    """Initialize a brand-new SQLite file with the full 3-layer schema."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False},
    )
    try:
        init_schema_on_engine(engine)
    finally:
        engine.dispose()


def finalize_sqlite_file(db_path: Path) -> None:
    """Flush WAL cleanly to DELETE mode and remove -wal/-shm sidecars."""
    p = Path(db_path)
    conn = sqlite3.connect(str(p))
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.commit()
    finally:
        conn.close()
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{p}{suffix}")
        if sidecar.exists():
            sidecar.unlink()


@contextmanager
def open_db_session(db_path: Path) -> Iterator[Session]:
    """Open an isolated read-write SQLAlchemy Session against `db_path`."""
    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False},
    )
    SessionMaker = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    db = SessionMaker()
    try:
        yield db
    finally:
        db.close()
        engine.dispose()


@contextmanager
def open_readonly_session(db_path: Path) -> Iterator[Session]:
    """Open a strictly immutable read-only SQLite session (`?mode=ro&immutable=1` + `query_only=ON`)."""
    uri = f"sqlite+pysqlite:///file:{Path(db_path).resolve()}?mode=ro&immutable=1&uri=true"
    engine = create_engine(uri, connect_args={"uri": True, "check_same_thread": False})
    SessionMaker = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    db = SessionMaker()
    try:
        db.execute(text("PRAGMA query_only=ON"))
        yield db
    finally:
        db.close()
        engine.dispose()


@contextmanager
def open_memory_session() -> Iterator[Session]:
    """Create a fresh 3-layer-initialized in-memory SQLite session safe for ASGI threads."""
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    init_schema_on_engine(engine)
    SessionMaker = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    db = SessionMaker()
    try:
        yield db
    finally:
        db.close()
        engine.dispose()


@contextmanager
def patch_taipei_today(target_date: date) -> Iterator[None]:
    """Patch `taipei_today` on scheduled_refresh and all valuation/pipeline modules that import it by value."""
    from contextlib import ExitStack
    import sys
    from unittest.mock import patch

    import backend.services.refresh_pipeline as rp_mod
    import backend.services.scheduled_refresh as sr_mod
    import backend.services.valuation_engine as ve_mod
    import backend.services.valuation_inputs as vi_mod

    modules: list[Any] = [sr_mod, ve_mod, vi_mod, rp_mod]
    for opt_name in ("backend.services.stock_analysis", "backend.main"):
        opt_mod = sys.modules.get(opt_name)
        if opt_mod is not None:
            modules.append(opt_mod)

    with ExitStack() as stack:
        for mod in modules:
            if hasattr(mod, "taipei_today"):
                stack.enter_context(patch.object(mod, "taipei_today", return_value=target_date))
        yield


def collect_database_status_keys(status_payload: dict[str, Any]) -> set[str]:
    """Collect normalized structured keys/table names from database_status(db) categories & coverage."""
    keys: set[str] = set()
    for cat in status_payload.get("categories") or []:
        if isinstance(cat, dict):
            for field in ("key", "table"):
                if cat.get(field):
                    keys.add(str(cat[field]).lower())
    cov = status_payload.get("coverage") or {}
    if isinstance(cov, dict):
        for ck, cv in cov.items():
            keys.add(str(ck).lower())
            if isinstance(cv, dict):
                for subk in cv.keys():
                    keys.add(str(subk).lower())
    return keys


def has_table_columns(db: Session, table_name: str, required_cols: set[str]) -> tuple[bool, set[str]]:
    """Return `(is_complete, actual_cols)` using `PRAGMA table_info` without raising."""
    rows = db.execute(text(f"PRAGMA table_info({table_name})")).fetchall()
    cols = {str(r[1]) for r in rows if r and len(r) > 1 and r[1]}
    return required_cols.issubset(cols), cols


DAILY_MARKET_VALUATION_COLS: set[str] = {
    "date",
    "stock_id",
    "official_pe",
    "pb_ratio",
    "dividend_yield",
    "dividend_year",
    "fiscal_yq",
    "source",
    "updated_at",
}


def seed_daily_market_valuation_if_present(
    db: Session,
    rows: list[dict[str, Any]],
) -> bool:
    """Seed `daily_market_valuation` rows when the M2 table exists; return False otherwise."""
    ok, _ = has_table_columns(db, "daily_market_valuation", DAILY_MARKET_VALUATION_COLS)
    if not ok:
        return False
    if not rows:
        return True
    db.execute(
        text(
            """
            INSERT OR REPLACE INTO daily_market_valuation(
                date, stock_id, official_pe, pb_ratio, dividend_yield,
                dividend_year, fiscal_yq, source, updated_at
            ) VALUES (
                :date, :stock_id, :official_pe, :pb_ratio, :dividend_yield,
                :dividend_year, :fiscal_yq, :source, :updated_at
            )
            """
        ),
        rows,
    )
    db.commit()
    return True


# ---------------------------------------------------------------------------
# Realistic TWSE Trading Calendar (~243 sessions / year, 9-day LNY closure)
# ---------------------------------------------------------------------------

def _twse_holidays_for_year(year: int) -> set[date]:
    """Deterministic Taiwan market holidays including a 9-day Lunar New Year closure."""
    holidays: set[date] = {
        date(year, 1, 1),
        date(year, 2, 28),
        date(year, 4, 4),
        date(year, 4, 5),
        date(year, 5, 1),
        date(year, 6, 10),
        date(year, 9, 17),
        date(year, 10, 10),
    }
    # 9-calendar-day Lunar New Year closure block every year.
    # For 2026: Sat 2026-02-14 .. Sun 2026-02-22 closed -> Fri 2026-02-13 -> Mon 2026-02-23
    # is exactly 10 calendar days / 1 trading session lag (<= 14d discontinuity, > 3d legacy lag).
    if year == 2026:
        lny_start = date(2026, 2, 14)
    elif year == 2025:
        lny_start = date(2025, 1, 25)
    elif year == 2024:
        lny_start = date(2024, 2, 8)
    elif year == 2023:
        lny_start = date(2023, 1, 20)
    elif year == 2022:
        lny_start = date(2022, 1, 29)
    elif year == 2021:
        lny_start = date(2021, 2, 10)
    else:
        lny_start = date(year, 2, 1)
    for offset in range(9):
        holidays.add(lny_start + timedelta(days=offset))
    # Add 3 extra bridge / spring holidays so annual count sits squarely around 242-244 sessions
    holidays.add(date(year, 4, 3))
    holidays.add(date(year, 6, 11))
    holidays.add(date(year, 9, 18))
    return holidays


def generate_twse_trading_dates(start: date, end: date) -> list[str]:
    """Return sorted ISO trading dates mimicking ~243 TWSE sessions per year."""
    holiday_cache: dict[int, set[date]] = {}
    out: list[str] = []
    cur = start
    while cur <= end:
        if cur.weekday() < 5:
            hset = holiday_cache.setdefault(cur.year, _twse_holidays_for_year(cur.year))
            if cur not in hset:
                out.append(cur.isoformat())
        cur += timedelta(days=1)
    return out


# ---------------------------------------------------------------------------
# 1. Synthetic ETF Universe (56 ETFs -> 52 Tracked + 4 Excluded; 25+ Stocks)
# ---------------------------------------------------------------------------

ETF_AS_OF = "2026-06-30"
ETF_PREV_DATE = "2026-06-29"

# 22 Domestic Active Equity ETFs
_ACTIVE_ETF_SPECS: tuple[tuple[str, str, str, float], ...] = (
    ("00980A", "主動野村臺灣優選", "野村", 420_000_000.0),
    ("00981A", "主動統一台股增長", "統一", 950_000_000.0),
    ("00982A", "主動保德信科技成長", "保德信", 620_000_000.0),
    ("00983A", "主動貝萊德台灣精選", "貝萊德", 580_000_000.0),
    ("00984A", "主動路博邁AI趨勢", "路博邁", 510_000_000.0),
    ("00985A", "主動施羅德台灣樂活", "施羅德", 490_000_000.0),
    ("00986A", "主動群益未報價", "群益", 460_000_000.0),
    ("00987A", "主動台新停牌測試", "台新", 440_000_000.0),
    ("00988A", "主動安聯台灣高息", "安聯", 430_000_000.0),
    ("00989A", "主動國泰半導體優勢", "國泰", 410_000_000.0),
    ("00990A", "主動富邦AI算力", "富邦", 400_000_000.0),
    ("00991A", "主動復華台灣成長", "復華", 390_000_000.0),
    ("00992A", "主動元大台股精選", "元大", 380_000_000.0),
    ("00993A", "主動中信台灣核心", "中信", 370_000_000.0),
    ("00994A", "主動兆豐台灣ESG", "兆豐", 360_000_000.0),
    ("00995A", "主動永豐台灣電動車", "永豐", 350_000_000.0),
    ("00996A", "主動凱基台灣金融", "凱基", 340_000_000.0),
    ("00997A", "主動零覆蓋測試", "元大", 330_000_000.0),
    ("00998A", "主動單日快照", "國泰", 320_000_000.0),
    ("00999A", "主動低覆蓋", "群益", 310_000_000.0),
    ("00401A", "主動統一電子精選", "統一", 300_000_000.0),
    ("00403A", "主動群益台灣創新", "群益", 290_000_000.0),
)

# 30 Top Domestic Passive Equity ETFs (descending units_outstanding)
_PASSIVE_ETF_SPECS: tuple[tuple[str, str, str, float], ...] = (
    ("0050", "元大台灣50", "元大", 5_000_000_000.0),
    ("0056", "元大高股息", "元大", 4_800_000_000.0),
    ("00878", "國泰永續高股息", "國泰", 4_600_000_000.0),
    ("00919", "群益台灣精選高息", "群益", 4_400_000_000.0),
    ("00929", "復華台灣科技優息", "復華", 4_200_000_000.0),
    ("006208", "富邦台50", "富邦", 4_000_000_000.0),
    ("00918", "大華優利高填息30", "大華", 3_800_000_000.0),
    ("0051", "元大中型100", "元大", 3_600_000_000.0),
    ("00713", "元大台灣高息低波", "元大", 3_400_000_000.0),
    ("0052", "富邦科技", "富邦", 3_200_000_000.0),
    ("00931", "統一台灣高息動能", "統一", 3_000_000_000.0),
    ("00932", "兆豐永續高息等權", "兆豐", 2_850_000_000.0),
    ("00933", "國泰台灣領袖50", "國泰", 2_700_000_000.0),
    ("00934", "中信成長高股息", "中信", 2_550_000_000.0),
    ("00935", "野村臺灣新科技50", "野村", 2_400_000_000.0),
    ("00936", "台新臺灣永續高息", "台新", 2_250_000_000.0),
    ("00937", "群益半導體收益", "群益", 2_100_000_000.0),
    ("00938", "凱基優選30", "凱基", 1_950_000_000.0),
    ("00939", "統一台灣高息動能二", "統一", 1_800_000_000.0),
    ("00940", "元大台灣價值高息", "元大", 1_650_000_000.0),
    ("00941", "中信上游半導體", "中信", 1_500_000_000.0),
    ("00942", "富邦特選高股息30", "富邦", 1_350_000_000.0),
    ("00943", "兆豐電子高息等權", "兆豐", 1_200_000_000.0),
    ("00944", "野村趨勢動能高息", "野村", 1_100_000_000.0),
    ("00945", "凱基台灣AI50", "凱基", 1_000_000_000.0),
    ("00946", "群益科技高息成長", "群益", 900_000_000.0),
    ("00947", "台新臺灣IC設計", "台新", 800_000_000.0),
    ("00948", "中信台灣ESG低碳", "中信", 700_000_000.0),
    ("00949", "復華台灣核心50", "復華", 600_000_000.0),
    ("00950", "永豐優息存股", "永豐", 500_000_000.0),
)

# 4 Excluded ETFs (2 below passive_limit=30 + 1 leveraged + 1 foreign)
_EXCLUDED_ETF_SPECS: tuple[tuple[str, str, str, str, int, int, float], ...] = (
    ("00952", "凱基台灣AI退休", "凱基", "國內成分證券指數股票型基金", 0, 1, 100_000_000.0),
    ("00953", "群益優選非投等", "群益", "國內成分證券指數股票型基金", 0, 1, 80_000_000.0),
    ("00631L", "元大台灣50正2", "元大", "國內成分證券槓桿型指數股票型基金", 0, 1, 2_000_000_000.0),
    ("00757", "統一FANG+", "統一", "國外成分證券指數股票型基金", 0, 0, 1_500_000_000.0),
)

_ETF_STOCK_SPECS: tuple[tuple[str, str, str, str, float], ...] = (
    ("8358", "金居", "電子零組件業", "PCB上游-銅箔", 150.0),
    ("2330", "台積電", "半導體業", "晶圓代工", 1050.0),
    ("2317", "鴻海", "其他電子業", "AI伺服器", 180.0),
    ("2454", "聯發科", "半導體業", "IC設計", 1320.0),
    ("2603", "長榮", "航運業", "航運", 210.0),
    ("2882", "國泰金", "金融保險", "金控", 65.0),
    ("2881", "富邦金", "金融保險", "金控", 88.0),
    ("1999", "零覆蓋股", "其他電子業", "測試零覆蓋", 42.0),
    ("1998", "未報價股", "其他電子業", "測試未報價", 55.0),
    ("1997", "停牌股", "其他電子業", "測試停牌", 38.0),
    ("2382", "廣達", "電腦及週邊設備業", "AI伺服器", 285.0),
    ("3231", "緯創", "電腦及週邊設備業", "AI伺服器", 118.0),
    ("6669", "緯穎", "電腦及週邊設備業", "AI伺服器", 2250.0),
    ("2357", "華碩", "電腦及週邊設備業", "AI伺服器", 590.0),
    ("3711", "日月光投控", "半導體業", "封測", 162.0),
    ("3017", "奇鋐", "電腦及週邊設備業", "散熱", 620.0),
    ("2308", "台達電", "電子零組件業", "電源管理", 410.0),
    ("3037", "欣興", "電子零組件業", "載板", 172.0),
    ("2345", "智邦", "通信網路業", "網通", 580.0),
    ("2609", "陽明", "航運業", "航運", 72.0),
    ("2615", "萬海", "航運業", "航運", 86.0),
    ("2606", "裕民", "航運業", "航運", 58.0),
    ("2605", "新興", "航運業", "航運", 29.0),
    ("2884", "玉山金", "金融保險", "金控", 29.5),
    ("2886", "兆豐金", "金融保險", "金控", 41.0),
    ("2891", "中信金", "金融保險", "金控", 37.5),
)


def _populate_etf_universe(
    db: Session,
    *,
    as_of_date: date = date(2026, 6, 30),
    prev_date: date = date(2026, 6, 29),
    lny_mode: bool = False,
    include_strategy_snapshot: bool = True,
) -> dict[str, Any]:
    """Populate a deterministic 56-ETF (52 tracked) + 26-stock universe."""
    now_s = f"{as_of_date.isoformat()}T18:00:00"
    start_date = date(2021, 1, 4)
    all_trading_dates = generate_twse_trading_dates(start_date, as_of_date)
    stock_trading_dates = all_trading_dates[-260:]  # ~1 year for individual stocks
    short_etf_dates = all_trading_dates[-320:]  # ~1.3 years for non-5y ETFs

    # 1. Stocks & theme cache
    stock_rows = []
    theme_rows = []
    for sid, name, industry, group, _base_p in _ETF_STOCK_SPECS:
        stock_rows.append(
            {
                "stock_id": sid,
                "name": name,
                "industry": industry,
                "list_date": "2010-01-04",
                "type": "twse",
                "updated_at": now_s,
            }
        )
        theme_rows.append(
            {
                "stock_id": sid,
                "name": name,
                "industry": industry,
                "precise_group": group,
                "hot_tags": json.dumps([group, industry], ensure_ascii=False),
                "updated_at": now_s,
            }
        )
    db.execute(
        text(
            """
            INSERT OR REPLACE INTO stock_basic(stock_id, name, industry, list_date, type, updated_at)
            VALUES(:stock_id, :name, :industry, :list_date, :type, :updated_at)
            """
        ),
        stock_rows,
    )
    db.execute(
        text(
            """
            INSERT OR REPLACE INTO stock_theme_cache(stock_id, name, industry, precise_group, hot_tags, updated_at)
            VALUES(:stock_id, :name, :industry, :precise_group, :hot_tags, :updated_at)
            """
        ),
        theme_rows,
    )

    # 2. Stock K-lines
    kline_rows: list[dict[str, Any]] = []
    for idx, (sid, _name, _ind, _grp, base_price) in enumerate(_ETF_STOCK_SPECS):
        if sid == "1998":
            # Explicitly unpriced: zero rows in kline_technical
            continue
        if sid == "1999":
            # Only 5 bars (< 21 bars -> no 20d return)
            dates_for_sid = stock_trading_dates[-5:]
        elif sid == "1997":
            # Suspended: last bar is ~90 calendar days before as_of
            cutoff_suspended = (as_of_date - timedelta(days=90)).isoformat()
            dates_for_sid = [d for d in stock_trading_dates if d <= cutoff_suspended]
        else:
            dates_for_sid = stock_trading_dates

        n = len(dates_for_sid)
        for i, d_iso in enumerate(dates_for_sid):
            # Mild deterministic uptrend so 20d return is positive and finite
            drift = 1.0 + 0.0005 * (i - n + 1) + 0.015 * math.sin((i + idx) * 0.17)
            close = round(max(1.0, base_price * drift), 2)
            op = round(close * 0.995, 2)
            hi = round(max(op, close) * 1.012, 2)
            lo = round(min(op, close) * 0.988, 2)
            kline_rows.append(
                {
                    "date": d_iso,
                    "stock_id": sid,
                    "open": op,
                    "high": hi,
                    "low": lo,
                    "close": close,
                    "volume": 2500 + (i % 7) * 200,
                    "kd_k": 55.0,
                    "kd_d": 50.0,
                    "boll_upper": round(close * 1.05, 2),
                    "boll_mid": close,
                    "boll_lower": round(close * 0.95, 2),
                    "ma20": round(close * 0.99, 2),
                    "ma20_slope_pct": 0.18,
                }
            )

    # 3. 56 ETF rows in etf_basic
    etf_basic_rows: list[dict[str, Any]] = []
    tracked_active_ids: list[str] = []
    tracked_passive_ids: list[str] = []
    for eid, name, issuer, units in _ACTIVE_ETF_SPECS:
        tracked_active_ids.append(eid)
        etf_basic_rows.append(
            {
                "etf_id": eid,
                "name": name,
                "full_name": f"{name}證券投資信託基金",
                "issuer": issuer,
                "fund_type": "國內成分證券指數股票型基金（主動式）",
                "is_active": 1,
                "is_domestic": 1,
                "listed_date": "2024-01-02",
                "units_outstanding": units,
                "updated_at": now_s,
            }
        )
    for eid, name, issuer, units in _PASSIVE_ETF_SPECS:
        tracked_passive_ids.append(eid)
        etf_basic_rows.append(
            {
                "etf_id": eid,
                "name": name,
                "full_name": f"{name}證券投資信託基金",
                "issuer": issuer,
                "fund_type": "國內成分證券指數股票型基金",
                "is_active": 0,
                "is_domestic": 1,
                "listed_date": "2015-01-05" if eid in ("0050", "0056", "0051", "0052", "006208") else "2023-01-03",
                "units_outstanding": units,
                "updated_at": now_s,
            }
        )
    for eid, name, issuer, ftype, is_act, is_dom, units in _EXCLUDED_ETF_SPECS:
        etf_basic_rows.append(
            {
                "etf_id": eid,
                "name": name,
                "full_name": f"{name}證券投資信託基金",
                "issuer": issuer,
                "fund_type": ftype,
                "is_active": is_act,
                "is_domestic": is_dom,
                "listed_date": "2023-01-03",
                "units_outstanding": units,
                "updated_at": now_s,
            }
        )

    db.execute(
        text(
            """
            INSERT OR REPLACE INTO etf_basic(
                etf_id, name, full_name, issuer, fund_type, is_active, is_domestic,
                listed_date, units_outstanding, updated_at
            ) VALUES(
                :etf_id, :name, :full_name, :issuer, :fund_type, :is_active, :is_domestic,
                :listed_date, :units_outstanding, :updated_at
            )
            """
        ),
        etf_basic_rows,
    )

    tracked_52 = tracked_active_ids + tracked_passive_ids

    # 4. ETF K-lines
    # - 0056 gets FULL 5y+ continuous series (2021-01-04..as_of) -> ~1,215 sessions in trailing 5y
    # - 0050 gets full 5y+ series with a 1:4 split jump on 2025-06-18 (200.0 -> 50.0, -75%)
    # - 00878 gets 4y continuous series (for retirement >= 3y auto-fill)
    # - All other 49 tracked ETFs get ~320 sessions ending on as_of_date
    split_date_iso = "2025-06-18"
    for e_idx, eid in enumerate(tracked_52):
        if eid == "0056":
            dates_for_etf = all_trading_dates
        elif eid == "0050":
            dates_for_etf = all_trading_dates
        elif eid == "00878":
            dates_for_etf = all_trading_dates[-900:]
        else:
            dates_for_etf = short_etf_dates

        n = len(dates_for_etf)
        for i, d_iso in enumerate(dates_for_etf):
            if eid == "0050":
                if d_iso < split_date_iso:
                    close = round(160.0 + 40.0 * (i / max(1, n - 1)), 2)
                else:
                    post_idx = i - sum(1 for x in dates_for_etf if x < split_date_iso)
                    close = round(50.0 * (1.0 + 0.0006 * post_idx), 2)
            elif eid == "0056":
                # Smooth positive compound growth from ~30.0 to ~42.0 over 5.5 years
                close = round(30.0 * ((1.0 + 0.00026) ** i), 2)
            else:
                base = 18.0 + (e_idx % 25) * 1.2
                close = round(base * (1.0 + 0.0003 * i + 0.01 * math.sin((i + e_idx) * 0.13)), 2)
            op = round(close * 0.996, 2)
            hi = round(max(op, close) * 1.008, 2)
            lo = round(min(op, close) * 0.992, 2)
            kline_rows.append(
                {
                    "date": d_iso,
                    "stock_id": eid,
                    "open": op,
                    "high": hi,
                    "low": lo,
                    "close": close,
                    "volume": 5000 + (i % 9) * 300,
                    "kd_k": 52.0,
                    "kd_d": 50.0,
                    "boll_upper": round(close * 1.04, 2),
                    "boll_mid": close,
                    "boll_lower": round(close * 0.96, 2),
                    "ma20": round(close * 0.995, 2),
                    "ma20_slope_pct": 0.12,
                }
            )

    # Batch insert kline_technical
    chunk = 4000
    insert_kline_sql = text(
        """
        INSERT OR REPLACE INTO kline_technical(
            date, stock_id, open, high, low, close, volume,
            kd_k, kd_d, boll_upper, boll_mid, boll_lower, ma20, ma20_slope_pct
        ) VALUES(
            :date, :stock_id, :open, :high, :low, :close, :volume,
            :kd_k, :kd_d, :boll_upper, :boll_mid, :boll_lower, :ma20, :ma20_slope_pct
        )
        """
    )
    for start_i in range(0, len(kline_rows), chunk):
        db.execute(insert_kline_sql, kline_rows[start_i : start_i + chunk])

    # 5. ETF Holdings Snapshots
    # Determine prev/cur holding dates
    if lny_mode:
        # LNY mode: market is 2026-02-23 (Mon), prior session is 2026-02-13 (Fri, 10 cal days / 1 session ago)
        cur_active_d = prev_date.isoformat()  # 2026-02-13
        prev_active_d = all_trading_dates[-3]  # 2026-02-12
        cur_passive_d = prev_date.isoformat()
        prev_passive_d = all_trading_dates[-3]
    else:
        cur_active_d = as_of_date.isoformat()   # 2026-06-30
        prev_active_d = prev_date.isoformat()   # 2026-06-29
        # Staggered passive disclosure: 0050 & 0056 on 06-30, other 28 passive ETFs on 06-29
        cur_passive_d = prev_date.isoformat()   # 2026-06-29
        prev_passive_d = all_trading_dates[-3]  # 2026-06-26

    stock_name_map = {s[0]: s[1] for s in _ETF_STOCK_SPECS}
    holding_rows: list[dict[str, Any]] = []

    def add_h(d_iso: str, eid: str, sid: str, w: float, shares: float) -> None:
        holding_rows.append(
            {
                "date": d_iso,
                "etf_id": eid,
                "stock_id": sid,
                "stock_name": stock_name_map.get(sid, sid),
                "weight_pct": w,
                "shares": shares,
                "updated_at": now_s,
            }
        )

    active_2330_holders: set[str] = set()
    passive_2330_holders: set[str] = set()

    # Special active ETFs
    # 00981A: holds 2330 (45%), 8358 (+10k shares), 2317, 2454, 2382 (total 80%); EXITS 2603 completely!
    for sid, w_prev, sh_prev, w_cur, sh_cur in (
        ("2330", 44.0, 2_000_000.0, 45.0, 2_050_000.0),
        ("8358", 7.0, 100_000.0, 8.0, 110_000.0),
        ("2317", 10.0, 500_000.0, 10.0, 500_000.0),
        ("2454", 10.0, 80_000.0, 10.0, 80_000.0),
        ("2382", 7.0, 200_000.0, 7.0, 200_000.0),
    ):
        add_h(prev_active_d, "00981A", sid, w_prev, sh_prev)
        add_h(cur_active_d, "00981A", sid, w_cur, sh_cur)
    # 2603 only on prev_active_d -> FULL EXIT on cur_active_d
    add_h(prev_active_d, "00981A", "2603", 5.0, 500_000.0)
    active_2330_holders.add("00981A")

    # 00982A (保德信, verified 0-div): EXITS 8358 (-120,000 shares)
    add_h(prev_active_d, "00982A", "8358", 4.0, 120_000.0)
    for sid, w, sh in (("2330", 30.0, 900_000.0), ("2454", 25.0, 120_000.0), ("3017", 25.0, 200_000.0)):
        add_h(prev_active_d, "00982A", sid, w, sh)
        add_h(cur_active_d, "00982A", sid, w, sh)
    active_2330_holders.add("00982A")

    # 00983A (貝萊德): EXITS 8358 (-80,000 shares) -> total 8358 net = +10k - 120k - 80k = -190k!
    add_h(prev_active_d, "00983A", "8358", 3.5, 80_000.0)
    for sid, w, sh in (("2330", 28.0, 800_000.0), ("2308", 27.0, 300_000.0), ("2345", 25.0, 150_000.0)):
        add_h(prev_active_d, "00983A", sid, w, sh)
        add_h(cur_active_d, "00983A", sid, w, sh)
    active_2330_holders.add("00983A")

    # 00986A: holds unpriced 1998 (+50k shares) + equal-zero-change tie-break stocks (2454 25% > 2317 15% > 2382 10%)
    add_h(prev_active_d, "00986A", "1998", 12.0, 100_000.0)
    add_h(cur_active_d, "00986A", "1998", 15.0, 150_000.0)
    for sid, w, sh in (("2317", 15.0, 200_000.0), ("2454", 25.0, 60_000.0), ("2382", 10.0, 100_000.0)):
        add_h(prev_active_d, "00986A", sid, w, sh)
        add_h(cur_active_d, "00986A", sid, w, sh)

    # 00987A: holds suspended 1997 (60%) + 2330 (30%)
    for sid, w, sh in (("1997", 60.0, 1_000_000.0), ("2330", 30.0, 200_000.0)):
        add_h(prev_active_d, "00987A", sid, w, sh)
        add_h(cur_active_d, "00987A", sid, w, sh)
    active_2330_holders.add("00987A")

    # 00997A: zero-coverage ETF holding ONLY 1999 (no strategy decision, only 5 K-line bars)
    add_h(prev_active_d, "00997A", "1999", 80.0, 500_000.0)
    add_h(cur_active_d, "00997A", "1999", 80.0, 500_000.0)

    # 00998A: single-snapshot ETF (cur_active_d ONLY) holding 2882 (exclusive holder!)
    add_h(cur_active_d, "00998A", "2882", 85.0, 1_200_000.0)

    # 00999A: low-coverage ETF (total weight 45% < 60%)
    for sid, w, sh in (("2330", 25.0, 300_000.0), ("2317", 20.0, 400_000.0)):
        add_h(prev_active_d, "00999A", sid, w, sh)
        add_h(cur_active_d, "00999A", sid, w, sh)
    active_2330_holders.add("00999A")

    # Remaining 14 active ETFs (5 hold 2330 so exact active_2330_holders = 10; 9 hold non-2330 blue chips)
    other_active = [
        eid for eid in tracked_active_ids
        if eid not in {"00981A", "00982A", "00983A", "00986A", "00987A", "00997A", "00998A", "00999A"}
    ]
    blue_chips = ["2317", "2454", "2382", "3231", "6669", "2357", "3711", "3017", "2308", "3037", "2345"]
    for idx, eid in enumerate(other_active):
        if idx < 5:
            active_2330_holders.add(eid)
            holdings_list = [
                ("2330", 24.0, 600_000.0 + idx * 10_000.0, 25.0, 620_000.0 + idx * 10_000.0),
                (blue_chips[idx % len(blue_chips)], 20.0, 300_000.0, 20.0, 310_000.0),
                (blue_chips[(idx + 1) % len(blue_chips)], 20.0, 250_000.0, 19.0, 240_000.0),
                (blue_chips[(idx + 2) % len(blue_chips)], 18.0, 200_000.0, 18.0, 200_000.0),
            ]
        else:
            holdings_list = [
                (blue_chips[idx % len(blue_chips)], 26.0, 350_000.0, 27.0, 360_000.0),
                (blue_chips[(idx + 1) % len(blue_chips)], 24.0, 280_000.0, 24.0, 280_000.0),
                (blue_chips[(idx + 2) % len(blue_chips)], 22.0, 220_000.0, 21.0, 210_000.0),
                ("2881", 12.0, 500_000.0, 12.0, 500_000.0),
            ]
        for sid, wp, sp, wc, sc in holdings_list:
            add_h(prev_active_d, eid, sid, wp, sp)
            add_h(cur_active_d, eid, sid, wc, sc)

    # Passive ETFs (30)
    # 0050 on cur_active_d (matches 00981A date; asymmetric weights 55% vs 45%, coverage 91% vs 80%)
    for sid, w, sh in (("2330", 55.0, 50_000_000.0), ("2317", 15.0, 40_000_000.0), ("2454", 15.0, 6_000_000.0), ("2382", 6.0, 10_000_000.0)):
        add_h(prev_active_d, "0050", sid, w, sh)
        add_h(cur_active_d, "0050", sid, w, sh + 100_000.0)
    passive_2330_holders.add("0050")

    # 0056 on cur_active_d (total 92%, 2330 at 15%)
    for sid, w, sh in (("2330", 15.0, 12_000_000.0), ("2317", 20.0, 35_000_000.0), ("2454", 15.0, 5_000_000.0), ("2382", 20.0, 18_000_000.0), ("2881", 22.0, 60_000_000.0)):
        add_h(prev_active_d, "0056", sid, w, sh)
        add_h(cur_active_d, "0056", sid, w, sh)
    passive_2330_holders.add("0056")

    # Other 28 passive ETFs: staggered disclosure date = cur_passive_d (06-29 in normal mode)
    other_passive = [eid for eid in tracked_passive_ids if eid not in {"0050", "0056"}]
    for idx, eid in enumerate(other_passive):
        holds_2330 = idx < 23  # 2 + 23 = 25 passive ETFs hold 2330!
        if holds_2330:
            passive_2330_holders.add(eid)
            plist = [
                ("2330", 22.0, 4_000_000.0, 22.0, 4_050_000.0),
                (blue_chips[idx % len(blue_chips)], 20.0, 2_000_000.0, 20.0, 2_000_000.0),
                ("2884", 18.0, 8_000_000.0, 18.0, 8_000_000.0),
                ("2886", 18.0, 6_000_000.0, 18.0, 6_000_000.0),
            ]
        else:
            plist = [
                ("2881", 25.0, 7_000_000.0, 25.0, 7_000_000.0),
                ("2884", 25.0, 9_000_000.0, 25.0, 9_000_000.0),
                ("2886", 20.0, 6_000_000.0, 20.0, 6_000_000.0),
                ("2891", 15.0, 5_000_000.0, 15.0, 5_000_000.0),
            ]
        for sid, wp, sp, wc, sc in plist:
            add_h(prev_passive_d, eid, sid, wp, sp)
            add_h(cur_passive_d, eid, sid, wc, sc)

    # Stale holdings for untracked passive #31/#32 (00952, 00953) to test ETF-F6 universe hygiene!
    for excluded_eid in ("00952", "00953"):
        add_h("2026-05-01", excluded_eid, "2330", 30.0, 1_000_000.0)
        add_h("2026-05-01", excluded_eid, "2317", 30.0, 1_000_000.0)

    db.execute(
        text(
            """
            INSERT OR REPLACE INTO etf_holdings(
                date, etf_id, stock_id, stock_name, weight_pct, shares, updated_at
            ) VALUES(
                :date, :etf_id, :stock_id, :stock_name, :weight_pct, :shares, :updated_at
            )
            """
        ),
        holding_rows,
    )

    # 6. Dividend Calendar, Coverage & Sync State (all 52 tracked covered; 00982A verified 0-div!)
    div_rows: list[dict[str, Any]] = []
    cov_rows: list[dict[str, Any]] = []
    name_by_etf = {r["etf_id"]: r["name"] for r in etf_basic_rows}

    for eid in tracked_52:
        if eid == "00982A":
            # Verified 0-dividend ETF
            cov_rows.append(
                {
                    "etf_id": eid,
                    "coverage_start": "2021-01-01",
                    "coverage_end": "2027-12-31",
                    "event_count": 0,
                    "source_url": TWSE_ETF_DIVIDEND_URL,
                    "updated_at": now_s,
                }
            )
            continue

        events_for_eid: list[tuple[str, float]] = []
        if eid == "0056":
            # Multi-year quarterly dividends (2021..2026) including >90d historical, <=90d recent, and upcoming 2026-07-20
            for yr in range(2021, 2026):
                for mm, dd, cash in ((1, 20, 0.70), (4, 20, 0.75), (7, 20, 0.80), (10, 20, 0.85)):
                    events_for_eid.append((f"{yr:04d}-{mm:02d}-{dd:02d}", cash))
            events_for_eid.extend(
                [
                    ("2026-01-20", 0.85),
                    ("2026-04-20", 0.90),
                    ("2026-07-20", 0.95),  # upcoming after 2026-06-30!
                ]
            )
        elif eid == "0050":
            for yr in range(2021, 2026):
                events_for_eid.append((f"{yr:04d}-01-18", 2.80))
                events_for_eid.append((f"{yr:04d}-07-18", 1.00))
            events_for_eid.append(("2026-01-19", 0.75))
            events_for_eid.append(("2026-07-22", 0.50))
        else:
            events_for_eid.extend(
                [
                    ("2025-07-18", 0.45),
                    ("2025-10-18", 0.45),
                    ("2026-01-18", 0.50),
                    ("2026-04-18", 0.50),
                    ("2026-07-24", 0.52),
                ]
            )

        for ex_iso, cash in events_for_eid:
            ex_d = date.fromisoformat(ex_iso)
            div_rows.append(
                {
                    "ex_date": ex_iso,
                    "etf_id": eid,
                    "etf_name": name_by_etf[eid],
                    "record_date": (ex_d + timedelta(days=5)).isoformat(),
                    "payment_date": (ex_d + timedelta(days=25)).isoformat(),
                    "cash_distribution": cash,
                    "announced_year": ex_d.year,
                    "source_url": TWSE_ETF_DIVIDEND_URL,
                    "updated_at": now_s,
                }
            )
        cov_rows.append(
            {
                "etf_id": eid,
                "coverage_start": "2021-01-01",
                "coverage_end": "2027-12-31",
                "event_count": len(events_for_eid),
                "source_url": TWSE_ETF_DIVIDEND_URL,
                "updated_at": now_s,
            }
        )

    db.execute(
        text(
            """
            INSERT OR REPLACE INTO etf_dividend_calendar(
                ex_date, etf_id, etf_name, record_date, payment_date,
                cash_distribution, announced_year, source_url, updated_at
            ) VALUES(
                :ex_date, :etf_id, :etf_name, :record_date, :payment_date,
                :cash_distribution, :announced_year, :source_url, :updated_at
            )
            """
        ),
        div_rows,
    )
    db.execute(
        text(
            """
            INSERT OR REPLACE INTO etf_dividend_coverage(
                etf_id, coverage_start, coverage_end, event_count, source_url, updated_at
            ) VALUES(
                :etf_id, :coverage_start, :coverage_end, :event_count, :source_url, :updated_at
            )
            """
        ),
        cov_rows,
    )
    db.execute(
        text(
            """
            INSERT OR REPLACE INTO etf_dividend_sync_state(
                source_key, coverage_start, coverage_end, row_count, source_row_count,
                tracked_etf_count, covered_etf_count, tracked_etf_ids_json, source_url, updated_at
            ) VALUES(
                :source_key, :coverage_start, :coverage_end, :row_count, :source_row_count,
                :tracked_etf_count, :covered_etf_count, :tracked_etf_ids_json, :source_url, :updated_at
            )
            """
        ),
        {
            "source_key": DIVIDEND_SOURCE_KEY,
            "coverage_start": "2021-01-01",
            "coverage_end": "2027-12-31",
            "row_count": len(div_rows),
            "source_row_count": max(600, len(div_rows)),
            "tracked_etf_count": len(tracked_52),
            "covered_etf_count": len(tracked_52),
            "tracked_etf_ids_json": json.dumps(sorted(tracked_52)),
            "source_url": TWSE_ETF_DIVIDEND_URL,
            "updated_at": now_s,
        },
    )

    db.commit()

    if include_strategy_snapshot:
        # Compute and cache genuine watermarked strategy_lab_snapshot (fast on 25 stocks)
        from backend.services.strategy_lab import get_strategy_lab_snapshot

        get_strategy_lab_snapshot(db, force=False)

    return {
        "as_of": as_of_date.isoformat(),
        "prev_date": prev_date.isoformat(),
        "tracked_52": tracked_52,
        "tracked_active_ids": tracked_active_ids,
        "tracked_passive_ids": tracked_passive_ids,
        "excluded_ids": [e[0] for e in _EXCLUDED_ETF_SPECS],
        "active_2330_count": len(active_2330_holders),
        "passive_2330_count": len(passive_2330_holders),
        "total_2330_count": len(active_2330_holders) + len(passive_2330_holders),
        "split_date": split_date_iso,
    }


def build_etf_universe_db(
    db_path: Path,
    *,
    include_strategy_snapshot: bool = True,
) -> dict[str, Any]:
    """Create an isolated copy of the 56-ETF (52 tracked) realistic ETF universe SQLite DB."""
    key = ("main", include_strategy_snapshot)
    if key not in _ETF_PROTOTYPE_CACHE or not _ETF_PROTOTYPE_CACHE[key][0].is_file():
        proto = _get_cache_root() / f"etf_proto_{int(include_strategy_snapshot)}.db"
        initialize_db_file(proto)
        with open_db_session(proto) as db:
            meta = _populate_etf_universe(db, include_strategy_snapshot=include_strategy_snapshot)
        finalize_sqlite_file(proto)
        _ETF_PROTOTYPE_CACHE[key] = (proto, meta)
    proto_path, meta = _ETF_PROTOTYPE_CACHE[key]
    db_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(proto_path, db_path)
    return dict(meta)


def build_lny_holiday_etf_db(db_path: Path) -> dict[str, Any]:
    """Create an ETF DB anchored on Mon 2026-02-23 right after the 9-day LNY closure (prior Fri 2026-02-13)."""
    key = ("lny",)
    if key not in _ETF_PROTOTYPE_CACHE or not _ETF_PROTOTYPE_CACHE[key][0].is_file():
        proto = _get_cache_root() / "etf_proto_lny.db"
        initialize_db_file(proto)
        with open_db_session(proto) as db:
            meta = _populate_etf_universe(
                db,
                as_of_date=date(2026, 2, 23),
                prev_date=date(2026, 2, 13),
                lny_mode=True,
                include_strategy_snapshot=False,
            )
        finalize_sqlite_file(proto)
        _ETF_PROTOTYPE_CACHE[key] = (proto, meta)
    proto_path, meta = _ETF_PROTOTYPE_CACHE[key]
    db_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(proto_path, db_path)
    return dict(meta)


def build_null_cash_dividend_etf_db(db_path: Path) -> dict[str, Any]:
    """Clone the ETF universe DB and set `cash_distribution = NULL` on one past `0056` dividend row."""
    meta = build_etf_universe_db(db_path, include_strategy_snapshot=False)
    with open_db_session(db_path) as db:
        db.execute(
            text(
                """
                UPDATE etf_dividend_calendar
                SET cash_distribution = NULL
                WHERE etf_id = '0056' AND ex_date = '2025-10-20'
                """
            )
        )
        db.commit()
    finalize_sqlite_file(db_path)
    return meta


def build_unpriced_only_etf_db(db_path: Path) -> dict[str, Any]:
    """Create an isolated minimal ETF DB whose ONLY changed holding is unpriced stock `1998`."""
    initialize_db_file(db_path)
    now_s = "2026-06-30T18:00:00"
    with open_db_session(db_path) as db:
        db.execute(
            text(
                """
                INSERT INTO stock_basic(stock_id, name, industry, list_date, type, updated_at)
                VALUES ('1998', '未報價股', '其他電子業', '2020-01-01', 'twse', :u),
                       ('2330', '台積電', '半導體業', '2010-01-01', 'twse', :u)
                """
            ),
            {"u": now_s},
        )
        db.execute(
            text(
                """
                INSERT INTO etf_basic(
                    etf_id, name, full_name, issuer, fund_type, is_active, is_domestic,
                    listed_date, units_outstanding, updated_at
                ) VALUES (
                    '00988A', '主動未報價測試', '主動未報價測試基金', '群益',
                    '國內成分證券指數股票型基金（主動式）', 1, 1, '2024-01-02', 500000000, :u
                )
                """
            ),
            {"u": now_s},
        )
        # Only 2330 has K-line; 1998 has ZERO K-line rows.
        for d_iso in ("2026-06-29", "2026-06-30"):
            db.execute(
                text(
                    """
                    INSERT INTO kline_technical(date, stock_id, open, high, low, close, volume)
                    VALUES (:d, '2330', 1000.0, 1010.0, 995.0, 1005.0, 20000)
                    """
                ),
                {"d": d_iso},
            )
        # 2330 is UNCHANGED between 06-29 and 06-30; ONLY 1998 changes (+50,000 shares)!
        db.execute(
            text(
                """
                INSERT INTO etf_holdings(date, etf_id, stock_id, stock_name, weight_pct, shares, updated_at)
                VALUES
                  ('2026-06-29', '00988A', '2330', '台積電', 50.0, 100000, :u),
                  ('2026-06-30', '00988A', '2330', '台積電', 50.0, 100000, :u),
                  ('2026-06-29', '00988A', '1998', '未報價股', 20.0, 100000, :u),
                  ('2026-06-30', '00988A', '1998', '未報價股', 25.0, 150000, :u)
                """
            ),
            {"u": now_s},
        )
        db.commit()
    finalize_sqlite_file(db_path)
    return {"as_of": "2026-06-30", "etf_id": "00988A", "unpriced_stock": "1998"}


# ---------------------------------------------------------------------------
# 2. Synthetic Valuation Universe (16 Archetypes A1..A16, as_of = 2026-07-15)
# ---------------------------------------------------------------------------

VALUATION_AS_OF = date(2026, 7, 15)


def _quarter_end_iso(year: int, quarter: int) -> str:
    end_map = {1: (3, 31), 2: (6, 30), 3: (9, 30), 4: (12, 31)}
    mm, dd = end_map[quarter]
    return date(year, mm, dd).isoformat()


def _iter_quarters_back(end_year: int, end_quarter: int, count: int) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    y, q = end_year, end_quarter
    for _ in range(count):
        out.append((y, q))
        q -= 1
        if q == 0:
            q = 4
            y -= 1
    out.reverse()
    return out


def _iter_months(start_ym: tuple[int, int], end_ym: tuple[int, int]) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    y, m = start_ym
    while (y, m) <= end_ym:
        out.append((y, m))
        m += 1
        if m > 12:
            m = 1
            y += 1
    return out


def _populate_valuation_universe(
    db: Session,
    *,
    as_of: date = VALUATION_AS_OF,
    seed_daily_market_val: bool = True,
) -> dict[str, Any]:
    """Populate all 16 valuation archetypes (A1..A16) with deterministic math oracles."""
    from backend.services.valuation_inputs import sync_curated_valuation_inputs

    now_s = f"{as_of.isoformat()}T18:00:00"
    stocks_basic: list[dict[str, Any]] = []
    themes: list[dict[str, Any]] = []
    eps_rows: list[dict[str, Any]] = []
    rev_rows: list[dict[str, Any]] = []
    kline_rows: list[dict[str, Any]] = []
    cap_rows: list[dict[str, Any]] = []
    dmv_rows: list[dict[str, Any]] = []

    def add_stock(
        sid: str,
        name: str,
        industry: str,
        *,
        theme_industry: str | None = None,
        precise_group: str | None = None,
        market: str = "twse",
        add_theme: bool = True,
    ) -> None:
        stocks_basic.append(
            {
                "stock_id": sid,
                "name": name,
                "industry": industry,
                "list_date": "2015-01-05",
                "type": market,
                "updated_at": now_s,
            }
        )
        if add_theme:
            themes.append(
                {
                    "stock_id": sid,
                    "name": name,
                    "industry": theme_industry if theme_industry is not None else industry,
                    "precise_group": precise_group or industry,
                    "hot_tags": json.dumps([precise_group or industry], ensure_ascii=False),
                    "updated_at": now_s,
                }
            )

    def add_eps(sid: str, year: int, quarter: int, eps_val: float, source: str = "mops") -> None:
        eps_rows.append(
            {
                "date": _quarter_end_iso(year, quarter),
                "stock_id": sid,
                "eps_basic": float(eps_val),
                "eps_diluted": float(eps_val),
                "source": source,
                "year": year,
                "quarter": quarter,
                "updated_at": now_s,
            }
        )

    def add_monthly_kline_series(
        sid: str,
        months_and_closes: list[tuple[tuple[int, int], float]],
        *,
        final_as_of_close: float | None = None,
    ) -> None:
        for (yy, mm), c_val in months_and_closes:
            # 2 trading days inside each month (10th & 20th clamped to weekday) so monthly AVG == c_val exactly
            for day_num in (10, 20):
                d = date(yy, mm, day_num)
                if d > as_of:
                    continue
                if d.weekday() == 5:
                    d = d - timedelta(days=1)
                elif d.weekday() == 6:
                    d = d + timedelta(days=1)
                if d > as_of:
                    continue
                kline_rows.append(
                    {
                        "date": d.isoformat(),
                        "stock_id": sid,
                        "open": c_val,
                        "high": round(c_val * 1.01, 4),
                        "low": round(c_val * 0.99, 4),
                        "close": c_val,
                        "volume": 3000,
                    }
                )
        if final_as_of_close is not None:
            kline_rows.append(
                {
                    "date": as_of.isoformat(),
                    "stock_id": sid,
                    "open": final_as_of_close,
                    "high": round(final_as_of_close * 1.01, 4),
                    "low": round(final_as_of_close * 0.99, 4),
                    "close": final_as_of_close,
                    "volume": 5000,
                }
            )

    def add_monthly_revs(
        sid: str,
        months: list[tuple[int, int]],
        rev_thousands: float,
        yoy_pct: float | None = 5.0,
    ) -> None:
        for yy, mm in months:
            rev_rows.append(
                {
                    "date": date(yy, mm, 1).isoformat(),
                    "stock_id": sid,
                    "revenue": rev_thousands,
                    "revenue_year": yy,
                    "revenue_month": mm,
                    "yoy_pct": yoy_pct,
                    "updated_at": now_s,
                }
            )

    def add_capital(sid: str, shares: float, diluted: float | None = None) -> None:
        cap_rows.append(
            {
                "date": "2026-06-30",
                "stock_id": sid,
                "issued_common_shares": shares,
                "diluted_shares": diluted if diluted is not None else shares,
                "source_name": "TWSE OpenAPI",
                "source_url": "https://openapi.twse.com.tw/v1/opendata/t187ap03_L",
                "updated_at": now_s,
            }
        )

    def add_dmv(sid: str, pe: float | None, pb: float | None, dy: float | None, d_iso: str | None = None) -> None:
        dmv_rows.append(
            {
                "date": d_iso or as_of.isoformat(),
                "stock_id": sid,
                "official_pe": pe,
                "pb_ratio": pb,
                "dividend_yield": dy,
                "dividend_year": 2025,
                "fiscal_yq": "2026Q1",
                "source": "twse_bwibbu",
                "updated_at": now_s,
            }
        )

    rev_12m = _iter_months((2025, 7), (2026, 6))  # 12 consecutive filed months as of 2026-07-15

    # ------------------------------------------------------------------
    # A1: 2330 (台積電) - Clean 5Y Own-PE + Curated Consensus (2027 median 130.72)
    # ------------------------------------------------------------------
    add_stock("2330", "台積電", "半導體業", precise_group="晶圓代工")
    q24 = _iter_quarters_back(2026, 1, 24)  # 2020Q2 .. 2026Q1
    for idx, (yy, qq) in enumerate(q24):
        if idx < 20:
            val = 12.50  # ttm = 50.0 across historical months
        else:
            val = [16.0, 18.0, 19.0, 22.08][idx - 20]  # latest 4Q sum = 75.08
        add_eps("2330", yy, qq, val, source="mops")
    # 60 months 2021-08..2026-06 (59 historical) + 2026-07 -> compute close_avg so monthly PE == 15.0 + 0.25*i
    months_2330 = _iter_months((2021, 8), (2026, 6))
    # Track exact TTM at each month-end for 2330 so PE sequence is exact!
    # For 2021-08..2025-07 (avail <= 2025Q1 -> 4x 12.50 = 50.0); 2025-08..10 -> 53.5; 2025-11..2026-02 -> 59.0; 2026-03..04 -> 65.5; 2026-05..06 -> 75.08
    def _ttm_2330_at(yy: int, mm: int) -> float:
        ym = (yy, mm)
        if ym < (2025, 8):
            return 50.0
        if ym < (2025, 11):
            return 53.5
        if ym < (2026, 3):
            return 59.0
        if ym < (2026, 5):
            return 65.5
        return 75.08

    mc_2330 = [
        ((yy, mm), round((15.0 + 0.25 * i) * _ttm_2330_at(yy, mm), 4))
        for i, (yy, mm) in enumerate(months_2330)
    ]
    add_monthly_kline_series("2330", mc_2330, final_as_of_close=2415.0)
    add_monthly_revs("2330", rev_12m, 260_000_000.0, yoy_pct=18.0)
    add_capital("2330", 25_932_733_242.0)
    add_dmv("2330", pe=32.17, pb=6.80, dy=1.85)

    # ------------------------------------------------------------------
    # A2: 8358 (金居) - Required Stock, 20Q Stable TTM=10.0, Early <4Q Months
    # ------------------------------------------------------------------
    add_stock("8358", "金居", "電子零組件業", precise_group="PCB上游-銅箔", market="tpex")
    for yy, qq in _iter_quarters_back(2026, 1, 20):  # 2021Q2 .. 2026Q1
        add_eps("8358", yy, qq, 2.50, source="mops")
    # K-lines 2021-11 .. 2026-06:
    # - 2021-11..2022-04 (6m) have <4Q available (only 2021Q2..Q4 until 2022-05-15!) -> MUST yield NULL monthly_pe.pe!
    # - 2022-05..2026-06 (50m) have 4Q TTM = 10.0; smooth wave 120 -> 240 -> 160 -> 150 (all month steps < 7%, zero >35% split jump!)
    early_8358 = [((yy, mm), 120.0) for yy, mm in _iter_months((2021, 11), (2022, 4))]
    valid_8358_months = _iter_months((2022, 5), (2026, 6))
    valid_8358 = [
        (
            (yy, mm),
            round((12.0 + 0.5 * i) * 10.0, 2)
            if i <= 24
            else round((24.0 - 0.32 * (i - 24)) * 10.0, 2),
        )
        for i, (yy, mm) in enumerate(valid_8358_months)
    ]
    add_monthly_kline_series("8358", early_8358 + valid_8358, final_as_of_close=150.0)
    add_monthly_revs("8358", rev_12m, 100_000.0, yoy_pct=5.0)
    add_capital("8358", 252_600_000.0)
    add_dmv("8358", pe=15.0, pb=3.10, dy=4.20)

    # ------------------------------------------------------------------
    # A3: 7001 (1Q), 7002 (2Q), 7003 (3Q) - Partial Quarter <4Q
    # ------------------------------------------------------------------
    months_25 = _iter_months((2024, 6), (2026, 6))
    for sid, q_cnt in (("7001", 1), ("7002", 2), ("7003", 3)):
        add_stock(sid, f"缺季測試{q_cnt}Q", "孤立測試業", precise_group=f"孤立缺季{q_cnt}")
        for yy, qq in _iter_quarters_back(2026, 1, q_cnt):
            add_eps(sid, yy, qq, 2.50, source="mops")
        add_monthly_kline_series(sid, [(ym, 150.0) for ym in months_25], final_as_of_close=150.0)

    # ------------------------------------------------------------------
    # A4: 7004 - Gap Quarter (missing 2025Q3)
    # ------------------------------------------------------------------
    add_stock("7004", "跳季測試", "孤立測試業", precise_group="孤立跳季")
    for yy, qq in ((2025, 1), (2025, 2), (2025, 4), (2026, 1)):
        add_eps("7004", yy, qq, 2.00, source="mops")
    add_monthly_kline_series("7004", [(ym, 150.0) for ym in months_25], final_as_of_close=150.0)

    # ------------------------------------------------------------------
    # A5: 7005 - Stale 2023 EPS
    # ------------------------------------------------------------------
    add_stock("7005", "過期財報股", "孤立測試業", precise_group="孤立過期")
    for qq in (1, 2, 3, 4):
        add_eps("7005", 2023, qq, 2.50, source="mops")
    add_monthly_kline_series("7005", [(ym, 150.0) for ym in months_25], final_as_of_close=150.0)

    # ------------------------------------------------------------------
    # A6: 7006 - 8Q Constant-15x Inflation Trap
    # ------------------------------------------------------------------
    add_stock("7006", "常數本益比陷阱", "孤立測試業", precise_group="孤立陷阱")
    for yy, qq in _iter_quarters_back(2026, 1, 8):  # 2024Q2 .. 2026Q1
        add_eps("7006", yy, qq, 2.50, source="mops")
    add_monthly_kline_series("7006", [(ym, 150.0) for ym in months_25], final_as_of_close=150.0)

    # ------------------------------------------------------------------
    # A7: 7101 (Cyclical Peak Value Trap) & 7102 (Non-Cyclical Deteriorating)
    # ------------------------------------------------------------------
    trap_eps = [
        (2024, 2, 4.0), (2024, 3, 4.5), (2024, 4, 4.5), (2025, 1, 4.0),
        (2025, 2, 5.0), (2025, 3, 5.0), (2025, 4, 1.50), (2026, 1, 1.00),
    ]
    months_30 = _iter_months((2024, 1), (2026, 6))
    for sid, name, ind, grp in (
        ("7101", "景氣循環陷阱", "航運業", "航運"),
        ("7102", "衰退價值陷阱", "電子零組件業", "衰退測試"),
    ):
        add_stock(sid, name, ind, precise_group=grp)
        # Add 16 prior quarters so own PE history has >=20 months too
        for yy, qq in _iter_quarters_back(2024, 1, 12):
            add_eps(sid, yy, qq, 3.5, source="mops")
        for yy, qq, ev in trap_eps:
            add_eps(sid, yy, qq, ev, source="mops")
        add_monthly_kline_series(
            sid,
            [(ym, round(90.0 + 2.0 * (i % 15), 2)) for i, ym in enumerate(months_30)],
            final_as_of_close=100.0,
        )
        for (yy, mm), yoy in zip(((2026, 4), (2026, 5), (2026, 6)), (-35.0, -40.0, -45.0)):
            rev_rows.append(
                {
                    "date": date(yy, mm, 1).isoformat(),
                    "stock_id": sid,
                    "revenue": 500_000.0,
                    "revenue_year": yy,
                    "revenue_month": mm,
                    "yoy_pct": yoy,
                    "updated_at": now_s,
                }
            )
        add_capital(sid, 200_000_000.0)
        add_dmv(sid, pe=8.0, pb=0.95, dy=6.50)

    # ------------------------------------------------------------------
    # A8: 7103 - Loss-Making Improving-Loss (-0.30 -> -0.10)
    # ------------------------------------------------------------------
    add_stock("7103", "虧損收斂股", "電子零組件業", precise_group="虧損測試")
    for yy, qq, ev in ((2025, 1, -0.50), (2025, 2, -0.40), (2025, 3, -0.35), (2025, 4, -0.30), (2026, 1, -0.10)):
        add_eps("7103", yy, qq, ev, source="mops")
    add_monthly_kline_series("7103", [(ym, 25.0) for ym in months_25], final_as_of_close=25.0)
    add_monthly_revs("7103", [(2026, 4), (2026, 5), (2026, 6)], 80_000.0, yoy_pct=5.0)

    # ------------------------------------------------------------------
    # A9: 7104 (Seasonal Q1-Heavy) & 7105 (1000% Revenue Spike Cap)
    # ------------------------------------------------------------------
    add_stock("7104", "旺季首季股", "電子零組件業", precise_group="季節測試")
    for yr in (2023, 2024, 2025):
        for qq, ev in ((1, 5.0), (2, 2.0), (3, 1.5), (4, 1.5)):
            add_eps("7104", yr, qq, ev, source="mops")
    add_eps("7104", 2026, 1, 5.0, source="mops")
    add_monthly_kline_series("7104", [(ym, 120.0) for ym in months_25], final_as_of_close=120.0)

    add_stock("7105", "營收暴衝股", "電子零組件業", precise_group="營收暴衝測試")
    for yy, qq in _iter_quarters_back(2026, 1, 8):
        add_eps("7105", yy, qq, 0.50, source="mops")  # ttm = 2.0
    add_monthly_kline_series("7105", [(ym, 40.0) for ym in months_25], final_as_of_close=40.0)
    add_monthly_revs("7105", [(2026, 4), (2026, 5), (2026, 6)], 300_000.0, yoy_pct=1000.0)

    # ------------------------------------------------------------------
    # A10: Mixed Industry Codes ("24" vs "半導體業") + 65 Peers + Leave-One-Out
    # ------------------------------------------------------------------
    add_stock("7201", "代碼半導體主體", "24", precise_group="孤立半導體", add_theme=False)
    for yy, qq in _iter_quarters_back(2026, 1, 8):
        add_eps("7201", yy, qq, 2.50, source="mops")  # ttm = 10.0
    # Only 8 own PE months (<20) and extreme own PE = 190x (close=1900)
    add_monthly_kline_series(
        "7201",
        [(ym, 1900.0) for ym in _iter_months((2025, 11), (2026, 6))],
        final_as_of_close=1900.0,
    )
    add_capital("7201", 100_000_000.0)

    # 65 peers: 6101..6133 raw "24" (no theme cache), 6134..6165 Chinese "半導體業"
    # PE distribution: first 5 = 8..10x, middle 55 = 12..25x, last 5 = 30..40x
    peer_pes_65: list[float] = (
        [8.0, 8.5, 9.0, 9.5, 10.0]
        + [round(12.0 + (13.0 * i / 54.0), 4) for i in range(55)]
        + [30.0, 32.5, 35.0, 37.5, 40.0]
    )
    for idx, pe_target in enumerate(peer_pes_65):
        pid = f"{6101 + idx:04d}"
        if idx < 33:
            add_stock(pid, f"代碼同業{idx+1}", "24", add_theme=False)
        else:
            add_stock(pid, f"中文同業{idx+1}", "半導體業", precise_group=f"半導體子群{idx % 5}")
        for yy, qq in _iter_quarters_back(2026, 1, 8):
            add_eps(pid, yy, qq, 2.50, source="mops")  # ttm = 10.0
        # Give clean close = pe_target * 10.0 across recent months
        add_monthly_kline_series(
            pid,
            [(ym, round(pe_target * 10.0, 2)) for ym in _iter_months((2025, 10), (2026, 6))],
            final_as_of_close=round(pe_target * 10.0, 2),
        )

    # Leave-one-out exact boundary:
    # 7202 in "光通訊-極限" with 7 peers (6201..6207) -> 8 total, 7 after leave-one-out (< 8!)
    add_stock("7202", "邊界七同業", "孤立產業七", precise_group="光通訊-極限")
    for yy, qq in _iter_quarters_back(2026, 1, 8):
        add_eps("7202", yy, qq, 2.0, source="mops")
    add_monthly_kline_series(
        "7202",
        [(ym, 120.0) for ym in _iter_months((2025, 11), (2026, 6))],
        final_as_of_close=120.0,
    )
    for idx in range(7):
        pid = f"{6201 + idx:04d}"
        add_stock(pid, f"極限同業{idx+1}", "孤立產業七", precise_group="光通訊-極限")
        for yy, qq in _iter_quarters_back(2026, 1, 8):
            add_eps(pid, yy, qq, 2.0, source="mops")
        c_p = round((12.0 + idx * 2.0) * 8.0, 2)
        add_monthly_kline_series(pid, [(ym, c_p) for ym in _iter_months((2025, 11), (2026, 6))], final_as_of_close=c_p)

    # 7203 in "光通訊-足夠" with 8 peers (6211..6218) -> 9 total, 8 after leave-one-out (== 8!)
    add_stock("7203", "邊界八同業", "孤立產業八", precise_group="光通訊-足夠")
    for yy, qq in _iter_quarters_back(2026, 1, 8):
        add_eps("7203", yy, qq, 2.0, source="mops")
    add_monthly_kline_series(
        "7203",
        [(ym, 120.0) for ym in _iter_months((2025, 11), (2026, 6))],
        final_as_of_close=120.0,
    )
    for idx in range(8):
        pid = f"{6211 + idx:04d}"
        add_stock(pid, f"足夠同業{idx+1}", "孤立產業八", precise_group="光通訊-足夠")
        for yy, qq in _iter_quarters_back(2026, 1, 8):
            add_eps(pid, yy, qq, 2.0, source="mops")
        c_p = round((12.0 + idx * 2.0) * 8.0, 2)
        add_monthly_kline_series(pid, [(ym, c_p) for ym in _iter_months((2025, 11), (2026, 6))], final_as_of_close=c_p)

    # ------------------------------------------------------------------
    # A11: 3363 (上詮) - Negative-EPS P/S Peer Fallback + Isolated Catalyst
    # ------------------------------------------------------------------
    add_stock("3363", "上詮", "通信網路業", precise_group="光通訊-CPO", market="tpex")
    for (yy, qq), ev in zip(_iter_quarters_back(2026, 1, 4), (-0.20, -0.25, -0.22, -0.21)):
        add_eps("3363", yy, qq, ev, source="mops")
    add_monthly_kline_series("3363", [(ym, 96.0) for ym in months_25], final_as_of_close=96.0)
    add_monthly_revs("3363", rev_12m, 160_000.0, yoy_pct=12.0)  # 12 * 160M = 1.92B; cap = 9.6B -> PS = 5.0
    add_capital("3363", 100_000_000.0)
    add_dmv("3363", pe=None, pb=4.50, dy=0.0)

    # 9 CPO peers (8001..8009) with P/S from 2.0 to 10.0
    for idx in range(9):
        pid = f"{8001 + idx:04d}"
        add_stock(pid, f"光通訊同業{idx+1}", "通信網路業", precise_group="光通訊-CPO")
        for yy, qq in _iter_quarters_back(2026, 1, 4):
            add_eps(pid, yy, qq, 1.50, source="mops")
        ps_target = 2.0 + idx * 1.0  # 2.0 .. 10.0
        # 12 * 100_000k = 1.2B revenue; shares = 100M -> rev/share = 12 -> close = ps_target * 12
        c_p = round(ps_target * 12.0, 2)
        add_monthly_kline_series(pid, [(ym, c_p) for ym in _iter_months((2025, 10), (2026, 6))], final_as_of_close=c_p)
        add_monthly_revs(pid, rev_12m, 100_000.0, yoy_pct=10.0)
        add_capital(pid, 100_000_000.0)

    # ------------------------------------------------------------------
    # A12: 2881 (富邦金) - Financial / P/B Reference Stock
    # ------------------------------------------------------------------
    add_stock("2881", "富邦金", "17", theme_industry="金融保險", precise_group="金控")
    for yy, qq in _iter_quarters_back(2026, 1, 20):
        add_eps("2881", yy, qq, 2.00, source="mops")
    add_monthly_kline_series(
        "2881",
        [(ym, round((8.5 + 0.15 * i) * 8.0, 2)) for i, ym in enumerate(_iter_months((2022, 6), (2026, 6)))],
        final_as_of_close=91.2,
    )
    add_capital("2881", 13_600_000_000.0)
    add_dmv("2881", pe=11.4, pb=1.25, dy=5.10)
    # Historical PB rows for 2881 and peers 2882/2884/2886 so P/B reference has rich context
    for m_off in range(1, 25):
        d_hist = (as_of - timedelta(days=30 * m_off)).isoformat()
        add_dmv("2881", pe=round(9.5 + 0.15 * m_off, 2), pb=round(0.95 + 0.025 * m_off, 3), dy=4.8, d_iso=d_hist)
    for pid, pname, pb_val in (("2882", "國泰金", 1.15), ("2884", "玉山金", 1.45), ("2886", "兆豐金", 1.65)):
        add_stock(pid, pname, "17", theme_industry="金融保險", precise_group="金控")
        for yy, qq in _iter_quarters_back(2026, 1, 20):
            add_eps(pid, yy, qq, 1.50, source="mops")
        add_monthly_kline_series(pid, [(ym, 55.0) for ym in _iter_months((2024, 6), (2026, 6))], final_as_of_close=55.0)
        add_capital(pid, 12_000_000_000.0)
        add_dmv(pid, pe=12.0, pb=pb_val, dy=4.5)

    # ------------------------------------------------------------------
    # A13: 7405 (Split >20m ago) & 7407 (Recent Split <20m ago)
    # ------------------------------------------------------------------
    add_stock("7405", "分割歷史足", "電子零組件業", precise_group="分割測試足")
    for yy, qq in _iter_quarters_back(2026, 1, 24):
        add_eps("7405", yy, qq, 2.50, source="mops")  # ttm = 10.0
    mc_7405 = []
    for ym in _iter_months((2021, 11), (2024, 5)):
        mc_7405.append((ym, 200.0))  # pre-split 20x
    for i, ym in enumerate(_iter_months((2024, 6), (2026, 6))):
        # Post-split 25 months around 9.5x..12.0x (50% drop from 200 -> 95 on 2024-06)
        mc_7405.append((ym, round(95.0 + 1.0 * i, 2)))
    add_monthly_kline_series("7405", mc_7405, final_as_of_close=110.0)

    add_stock("7407", "近期分割股", "半導體業", precise_group="孤立近期分割")
    for yy, qq in _iter_quarters_back(2026, 1, 24):
        add_eps("7407", yy, qq, 2.50, source="mops")  # ttm = 10.0
    mc_7407 = []
    for ym in _iter_months((2021, 11), (2025, 4)):
        mc_7407.append((ym, 200.0))  # pre-split 20x
    for i, ym in enumerate(_iter_months((2025, 5), (2026, 6))):
        # Post-split only 14 months (< 20 -> must fall back to normalized 半導體業 peers!)
        mc_7407.append((ym, round(98.0 + 0.8 * i, 2)))
    add_monthly_kline_series("7407", mc_7407, final_as_of_close=105.0)

    # ------------------------------------------------------------------
    # A14: 7501 (<NT$10 low-price) & 7502 (degenerate tiny EPS)
    # ------------------------------------------------------------------
    add_stock("7501", "銅板低價股", "電子零組件業", precise_group="低價測試")
    for yy, qq in _iter_quarters_back(2026, 1, 20):
        add_eps("7501", yy, qq, 0.125, source="mops")  # ttm = 0.50
    add_monthly_kline_series(
        "7501",
        [(ym, round((10.0 + 0.2 * i) * 0.50, 4)) for i, ym in enumerate(_iter_months((2024, 7), (2026, 6)))],
        final_as_of_close=6.15,
    )

    add_stock("7502", "極微獲利股", "孤立微型業", precise_group="孤立微型")
    for yy, qq in _iter_quarters_back(2026, 1, 20):
        add_eps("7502", yy, qq, 0.000125, source="mops")  # ttm = 0.0005 -> rounded bounds collapse to 0.01!
    add_monthly_kline_series(
        "7502",
        [(ym, round((10.0 + 0.8 * i) * 0.0005, 6)) for i, ym in enumerate(_iter_months((2024, 7), (2026, 6)))],
        final_as_of_close=0.015,
    )

    # ------------------------------------------------------------------
    # A15: 7301 (gap revenue) & 7302 (null newest YoY + unfiled 2026-07 rev)
    # ------------------------------------------------------------------
    add_stock("7301", "營收缺月股", "通信網路業", precise_group="光通訊-CPO")
    for yy, qq in _iter_quarters_back(2026, 1, 4):
        add_eps("7301", yy, qq, -0.30, source="mops")
    add_monthly_kline_series("7301", [(ym, 50.0) for ym in months_25], final_as_of_close=50.0)
    # 12 positive rev rows WITH a 2-month gap (missing 2026-01, 2026-02)
    gapped_12m = _iter_months((2025, 5), (2025, 12)) + _iter_months((2026, 3), (2026, 6))
    add_monthly_revs("7301", gapped_12m, 120_000.0, yoy_pct=8.0)
    add_capital("7301", 100_000_000.0)

    add_stock("7302", "空值年增股", "電子零組件業", precise_group="營收空值測試")
    for yy, qq in _iter_quarters_back(2026, 1, 8):
        add_eps("7302", yy, qq, 1.00, source="mops")  # ttm = 4.0
    add_monthly_kline_series("7302", [(ym, 60.0) for ym in months_25], final_as_of_close=60.0)
    add_monthly_revs("7302", [(2026, 3), (2026, 4), (2026, 5)], 150_000.0, yoy_pct=20.0)
    add_monthly_revs("7302", [(2026, 6)], 160_000.0, yoy_pct=None)  # newest filed has NULL YoY!
    add_monthly_revs("7302", [(2026, 7)], 900_000.0, yoy_pct=999.0)  # unfiled until 2026-08-10 > 2026-07-15!

    # ------------------------------------------------------------------
    # A16: Governance, Horizons (7401..7404), CB Dilution (7406), Delisted (9998)
    # ------------------------------------------------------------------
    for sid, name in (
        ("7401", "今年共識股"),
        ("7402", "兩機構共識"),
        ("7403", "過期共識股"),
        ("7404", "待審共識股"),
        ("7406", "可轉債稀釋股"),
    ):
        add_stock(sid, name, "電子零組件業", precise_group="治理測試")
        for yy, qq in _iter_quarters_back(2026, 1, 20):
            add_eps(sid, yy, qq, 2.50, source="mops")
        add_monthly_kline_series(
            sid,
            [(ym, round((11.0 + 0.3 * i) * 10.0, 2)) for i, ym in enumerate(_iter_months((2024, 7), (2026, 6)))],
            final_as_of_close=120.0,
        )
        add_capital(sid, 100_000_000.0)

    # Batch inserts
    db.execute(
        text(
            """
            INSERT OR REPLACE INTO stock_basic(stock_id, name, industry, list_date, type, updated_at)
            VALUES(:stock_id, :name, :industry, :list_date, :type, :updated_at)
            """
        ),
        stocks_basic,
    )
    if themes:
        db.execute(
            text(
                """
                INSERT OR REPLACE INTO stock_theme_cache(stock_id, name, industry, precise_group, hot_tags, updated_at)
                VALUES(:stock_id, :name, :industry, :precise_group, :hot_tags, :updated_at)
                """
            ),
            themes,
        )
    db.execute(
        text(
            """
            INSERT OR REPLACE INTO quarterly_eps(date, stock_id, eps_basic, eps_diluted, source, year, quarter, updated_at)
            VALUES(:date, :stock_id, :eps_basic, :eps_diluted, :source, :year, :quarter, :updated_at)
            """
        ),
        eps_rows,
    )
    if rev_rows:
        db.execute(
            text(
                """
                INSERT OR REPLACE INTO monthly_revenue(date, stock_id, revenue, revenue_year, revenue_month, yoy_pct, updated_at)
                VALUES(:date, :stock_id, :revenue, :revenue_year, :revenue_month, :yoy_pct, :updated_at)
                """
            ),
            rev_rows,
        )
    if cap_rows:
        db.execute(
            text(
                """
                INSERT OR REPLACE INTO stock_capital_snapshot(
                    date, stock_id, issued_common_shares, diluted_shares, source_name, source_url, updated_at
                ) VALUES(
                    :date, :stock_id, :issued_common_shares, :diluted_shares, :source_name, :source_url, :updated_at
                )
                """
            ),
            cap_rows,
        )
    ins_k = text(
        """
        INSERT OR REPLACE INTO kline_technical(date, stock_id, open, high, low, close, volume)
        VALUES(:date, :stock_id, :open, :high, :low, :close, :volume)
        """
    )
    for start_i in range(0, len(kline_rows), 4000):
        db.execute(ins_k, kline_rows[start_i : start_i + 4000])

    # Active convertible bond on 7406
    db.execute(
        text(
            """
            INSERT OR REPLACE INTO convertible_bond_snapshot(
                date, stock_id, bond_code, short_name, issue_date, maturity_date,
                issue_amount, outstanding_amount, conversion_price, listing_status, updated_at
            ) VALUES (
                '2026-07-10', '7406', '74061', '可轉債一', '2025-01-10', '2028-12-31',
                1000000000.0, 800000000.0, 80.0, 'listed', :u
            )
            """
        ),
        {"u": now_s},
    )

    # Sync real curated JSON estimates (2330) & catalysts (3363)
    sync_curated_valuation_inputs(db)

    # Seed governance test rows in forward_eps_estimate for 7401..7404
    fwd_rows = [
        # 7401: 3 approved current-year (2026) estimates -> median 18.0
        ("7401-2026-a", "7401", 2026, 17.0, "券商甲", "https://example.test/7401a", "甲看7401", "2026-06-01", "approved"),
        ("7401-2026-b", "7401", 2026, 18.0, "券商乙", "https://example.test/7401b", "乙看7401", "2026-06-10", "approved"),
        ("7401-2026-c", "7401", 2026, 19.0, "券商丙", "https://example.test/7401c", "丙看7401", "2026-06-20", "approved"),
        # 7402: 3 rows but ONLY 2 distinct institutions (券商甲 duplicate) -> NOT recommended!
        ("7402-2027-a1", "7402", 2027, 25.0, "券商甲", "https://example.test/7402a1", "甲舊", "2026-05-01", "approved"),
        ("7402-2027-a2", "7402", 2027, 26.0, "券商甲", "https://example.test/7402a2", "甲新", "2026-06-01", "approved"),
        ("7402-2027-b1", "7402", 2027, 27.0, "券商乙", "https://example.test/7402b1", "乙", "2026-06-05", "approved"),
        # 7403: 3 approved rows published 2025-10-01 (> 180 days before 2026-07-15) -> expired!
        ("7403-2027-a", "7403", 2027, 30.0, "券商甲", "https://example.test/7403a", "過期甲", "2025-10-01", "approved"),
        ("7403-2027-b", "7403", 2027, 31.0, "券商乙", "https://example.test/7403b", "過期乙", "2025-10-01", "approved"),
        ("7403-2027-c", "7403", 2027, 32.0, "券商丙", "https://example.test/7403c", "過期丙", "2025-10-01", "approved"),
        # 7404: 3 PENDING rows (RSS discovery) -> review queue only, NEVER drives forecast_eps!
        ("7404-2027-p1", "7404", 2027, 40.0, "新聞甲", "https://example.test/7404p1", "待審甲", "2026-06-15", "pending"),
        ("7404-2027-p2", "7404", 2027, 42.0, "新聞乙", "https://example.test/7404p2", "待審乙", "2026-06-16", "pending"),
        ("7404-2027-p3", "7404", 2027, 44.0, "新聞丙", "https://example.test/7404p3", "待審丙", "2026-06-17", "pending"),
    ]
    db.execute(
        text(
            """
            INSERT OR REPLACE INTO forward_eps_estimate(
                estimate_id, stock_id, target_year, eps, institution, source_url,
                source_title, published_at, discovered_at, review_status, reviewed_at, notes, updated_at
            ) VALUES (
                :eid, :sid, :ty, :eps, :inst, :url, :title, :pub, :pub, :st, :rev, '', :u
            )
            """
        ),
        [
            {
                "eid": r[0], "sid": r[1], "ty": r[2], "eps": r[3], "inst": r[4],
                "url": r[5], "title": r[6], "pub": r[7], "st": r[8],
                "rev": r[7] if r[8] == "approved" else None,
                "u": now_s,
            }
            for r in fwd_rows
        ],
    )

    # Stale delisted row 9998 in valuation_snapshot ONLY (not in stock_basic or kline_technical)
    db.execute(
        text(
            """
            INSERT OR REPLACE INTO valuation_snapshot(
                stock_id, as_of, forecast_eps, ttm_eps, annual_eps_est, current_close,
                tier, status, updated_at
            ) VALUES (
                '9998', '2025-12-31', 5.0, 5.0, 5.0, 50.0, '合理', 'ok_own_pe', :u
            )
            """
        ),
        {"u": now_s},
    )

    db.commit()

    dmv_seeded = False
    if seed_daily_market_val:
        dmv_seeded = seed_daily_market_valuation_if_present(db, dmv_rows)

    return {
        "as_of": as_of.isoformat(),
        "dmv_seeded": dmv_seeded,
        "dmv_rows": dmv_rows,
        "peer_pes_65": peer_pes_65,
    }


def build_valuation_universe_db(
    db_path: Path,
    *,
    as_of: date = VALUATION_AS_OF,
    seed_daily_market_val: bool = True,
) -> dict[str, Any]:
    """Create an isolated copy of the 16-archetype valuation universe SQLite DB."""
    key = (as_of.isoformat(), seed_daily_market_val)
    if key not in _VAL_PROTOTYPE_CACHE or not _VAL_PROTOTYPE_CACHE[key][0].is_file():
        proto = _get_cache_root() / f"val_proto_{as_of.isoformat()}_{int(seed_daily_market_val)}.db"
        initialize_db_file(proto)
        with open_db_session(proto) as db:
            meta = _populate_valuation_universe(
                db,
                as_of=as_of,
                seed_daily_market_val=seed_daily_market_val,
            )
        finalize_sqlite_file(proto)
        _VAL_PROTOTYPE_CACHE[key] = (proto, meta)
    proto_path, meta = _VAL_PROTOTYPE_CACHE[key]
    db_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(proto_path, db_path)
    return dict(meta)


def build_combined_export_db(db_path: Path) -> dict[str, Any]:
    """Build a combined ETF (52 tracked) + Valuation (2330/8358/3363/2881/7101) DB ready for full static export."""
    meta = build_etf_universe_db(db_path, include_strategy_snapshot=True)
    as_of = date.fromisoformat(meta["as_of"])
    now_s = f"{as_of.isoformat()}T18:00:00"
    with open_db_session(db_path) as db:
        # Add 20Q EPS + 12M revenue + capital + curated inputs + pending review queue item on existing stocks
        eps_rows: list[dict[str, Any]] = []
        rev_rows: list[dict[str, Any]] = []
        cap_rows: list[dict[str, Any]] = []
        dmv_rows: list[dict[str, Any]] = []
        for sid, q_eps, rev_k, shares, pb, dy, ope in (
            ("8358", 2.50, 100_000.0, 252_600_000.0, 3.10, 4.20, 15.0),
            ("2330", 16.00, 260_000_000.0, 25_932_733_242.0, 6.80, 1.85, 22.0),
            ("2317", 3.20, 500_000_000.0, 13_863_000_000.0, 1.60, 3.50, 14.0),
            ("2454", 18.00, 45_000_000.0, 1_600_000_000.0, 5.20, 4.10, 18.5),
            ("2881", 2.00, 12_000_000.0, 13_600_000_000.0, 1.25, 5.10, 11.4),
        ):
            for yy, qq in _iter_quarters_back(2026, 1, 20):
                eps_rows.append(
                    {
                        "date": _quarter_end_iso(yy, qq),
                        "stock_id": sid,
                        "eps_basic": q_eps,
                        "eps_diluted": q_eps,
                        "source": "mops",
                        "year": yy,
                        "quarter": qq,
                        "updated_at": now_s,
                    }
                )
            for yy, mm in _iter_months((2025, 6), (2026, 5)):
                rev_rows.append(
                    {
                        "date": date(yy, mm, 1).isoformat(),
                        "stock_id": sid,
                        "revenue": rev_k,
                        "revenue_year": yy,
                        "revenue_month": mm,
                        "yoy_pct": 10.0,
                        "updated_at": now_s,
                    }
                )
            cap_rows.append(
                {
                    "date": "2026-06-30",
                    "stock_id": sid,
                    "issued_common_shares": shares,
                    "diluted_shares": shares,
                    "source_name": "TWSE OpenAPI",
                    "source_url": "https://openapi.twse.com.tw/v1/opendata/t187ap03_L",
                    "updated_at": now_s,
                }
            )
            dmv_rows.append(
                {
                    "date": as_of.isoformat(),
                    "stock_id": sid,
                    "official_pe": ope,
                    "pb_ratio": pb,
                    "dividend_yield": dy,
                    "dividend_year": 2025,
                    "fiscal_yq": "2026Q1",
                    "source": "twse_bwibbu",
                    "updated_at": now_s,
                }
            )
        db.execute(
            text(
                """
                INSERT OR REPLACE INTO quarterly_eps(date, stock_id, eps_basic, eps_diluted, source, year, quarter, updated_at)
                VALUES(:date, :stock_id, :eps_basic, :eps_diluted, :source, :year, :quarter, :updated_at)
                """
            ),
            eps_rows,
        )
        db.execute(
            text(
                """
                INSERT OR REPLACE INTO monthly_revenue(date, stock_id, revenue, revenue_year, revenue_month, yoy_pct, updated_at)
                VALUES(:date, :stock_id, :revenue, :revenue_year, :revenue_month, :yoy_pct, :updated_at)
                """
            ),
            rev_rows,
        )
        db.execute(
            text(
                """
                INSERT OR REPLACE INTO stock_capital_snapshot(
                    date, stock_id, issued_common_shares, diluted_shares, source_name, source_url, updated_at
                ) VALUES(:date, :stock_id, :issued_common_shares, :diluted_shares, :source_name, :source_url, :updated_at)
                """
            ),
            cap_rows,
        )
        seed_daily_market_valuation_if_present(db, dmv_rows)
        # Seed 24 monthly_pe rows for 8358 and 2330 so valuation bands are ok_own_pe right away
        mpe_rows = []
        for sid, ttm, base_pe in (("8358", 10.0, 12.0), ("2330", 64.0, 15.0), ("2317", 12.8, 10.0), ("2454", 72.0, 14.0), ("2881", 8.0, 9.0)):
            for i, (yy, mm) in enumerate(_iter_months((2024, 7), (2026, 6))):
                pe_v = round(base_pe + 0.35 * i, 3)
                mpe_rows.append(
                    {
                        "ym": f"{yy:04d}-{mm:02d}",
                        "stock_id": sid,
                        "close_avg": round(pe_v * ttm, 2),
                        "ttm_eps": ttm,
                        "pe": pe_v,
                        "updated_at": now_s,
                    }
                )
        db.execute(
            text(
                """
                INSERT OR REPLACE INTO monthly_pe(ym, stock_id, close_avg, ttm_eps, pe, updated_at)
                VALUES(:ym, :stock_id, :close_avg, :ttm_eps, :pe, :updated_at)
                """
            ),
            mpe_rows,
        )
        db.execute(
            text(
                """
                INSERT OR REPLACE INTO forward_eps_estimate(
                    estimate_id, stock_id, target_year, eps, institution, source_url,
                    source_title, published_at, discovered_at, review_status, reviewed_at, notes, updated_at
                ) VALUES (
                    '8358-2027-pending-1', '8358', 2027, 13.5, '公開新聞', 'https://example.test/8358',
                    '金居2027EPS預估', '2026-06-20', '2026-06-20', 'pending', NULL, '', :u
                )
                """
            ),
            {"u": now_s},
        )
        db.commit()
        from backend.services.valuation_engine import rebuild_valuation_snapshot
        from backend.services.valuation_inputs import sync_curated_valuation_inputs

        sync_curated_valuation_inputs(db)
        rebuild_valuation_snapshot(db, as_of=as_of)
    finalize_sqlite_file(db_path)
    return meta
