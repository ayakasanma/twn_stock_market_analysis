"""Deterministic multi-year Taiwan stock market SQLite fixture builders for E2E tests.

Architecture & Guardrails:
- Pure Python stdlib + numpy + pandas + SQLAlchemy + public backend schema initializers.
- Strict 3-layer schema creation:
    1) import backend.models -> Base.metadata.create_all(bind=engine)
    2) backend.services.db_migrations.run_migrations(engine)
    3) ensure_pattern_rank_tables(db), ensure_pattern_backtest_tables(db),
       ensure_strategy_lab_table(db), plus kline_adjusted_research DDL.
- Enforces exact Taiwan units:
    * kline_technical.volume, daily_chip.{buy, sell}: board lots (張)
    * institutional_daily.{buy, sell}, custodian_shareholders.unit, etf_holdings.shares: shares (股)
    * monthly_revenue.revenue: NT$ thousands
- Never mutates repository chip_strategy.db, never uses backend.database.SessionLocal,
  never makes external network calls, and flushes SQLite WAL into DELETE journal mode
  unless leave_active_wal=True is requested.
"""
from __future__ import annotations

import atexit
import json
import math
import os
import shutil
import sqlite3
import tempfile
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from tests_e2e.helpers.contracts import BASELINE_STRATEGY_FAMILIES


# 25 deterministic 4-digit Taiwan stocks across 4 precise_group cohorts
STOCK_SPECS: tuple[dict[str, str], ...] = (
    # Group A: AI伺服器 (8 peers -> clears MIN_PRECISE_PEERS=8 & breadth>=3)
    {"stock_id": "8358", "name": "金居", "industry": "電子零組件業", "precise_group": "AI伺服器", "role": "leader"},
    {"stock_id": "2330", "name": "台積電", "industry": "半導體業", "precise_group": "AI伺服器", "role": "leader"},
    {"stock_id": "2382", "name": "廣達", "industry": "電腦及週邊設備業", "precise_group": "AI伺服器", "role": "leader"},
    {"stock_id": "3231", "name": "緯創", "industry": "電腦及週邊設備業", "precise_group": "AI伺服器", "role": "leader"},
    {"stock_id": "6669", "name": "緯穎", "industry": "電腦及週邊設備業", "precise_group": "AI伺服器", "role": "leader"},
    {"stock_id": "2317", "name": "鴻海", "industry": "其他電子業", "precise_group": "AI伺服器", "role": "leader"},
    {"stock_id": "2357", "name": "華碩", "industry": "電腦及週邊設備業", "precise_group": "AI伺服器", "role": "leader"},
    {"stock_id": "3711", "name": "日月光投控", "industry": "半導體業", "precise_group": "AI伺服器", "role": "leader"},
    # Group B: 網通與散熱 (5 peers -> Boll squeeze & chart patterns)
    {"stock_id": "2454", "name": "聯發科", "industry": "半導體業", "precise_group": "網通與散熱", "role": "squeeze"},
    {"stock_id": "3017", "name": "奇鋐", "industry": "電腦及週邊設備業", "precise_group": "網通與散熱", "role": "squeeze"},
    {"stock_id": "2308", "name": "台達電", "industry": "電子零組件業", "precise_group": "網通與散熱", "role": "squeeze"},
    {"stock_id": "3037", "name": "欣興", "industry": "電子零組件業", "precise_group": "網通與散熱", "role": "squeeze"},
    {"stock_id": "2345", "name": "智邦", "industry": "通信網路業", "precise_group": "網通與散熱", "role": "squeeze"},
    # Group C: 航運高殖利率 (5 peers -> ex-dividend gaps, distribution, high_risk, next_day_pressure)
    {"stock_id": "2603", "name": "長榮", "industry": "航運業", "precise_group": "航運高殖利率", "role": "shipping_exdiv"},
    {"stock_id": "2609", "name": "陽明", "industry": "航運業", "precise_group": "航運高殖利率", "role": "shipping_exdiv"},
    {"stock_id": "2615", "name": "萬海", "industry": "航運業", "precise_group": "航運高殖利率", "role": "high_risk"},
    {"stock_id": "2606", "name": "裕民", "industry": "航運業", "precise_group": "航運高殖利率", "role": "next_day_pressure"},
    {"stock_id": "2605", "name": "新興", "industry": "航運業", "precise_group": "航運高殖利率", "role": "bearish_pattern"},
    # Group D: 金融與異常測試 (7 peers -> floor reversals + controlled anomalies)
    {"stock_id": "2881", "name": "富邦金", "industry": "金融保險業", "precise_group": "金融與異常測試", "role": "floor_reversal"},
    {"stock_id": "2882", "name": "國泰金", "industry": "金融保險業", "precise_group": "金融與異常測試", "role": "floor_reversal"},
    {"stock_id": "1901", "name": "測試漲停", "industry": "電子零組件業", "precise_group": "金融與異常測試", "role": "anomaly_limit_up"},
    {"stock_id": "1902", "name": "測試跌停", "industry": "電子零組件業", "precise_group": "金融與異常測試", "role": "anomaly_limit_down"},
    {"stock_id": "1903", "name": "測試斷層", "industry": "電子零組件業", "precise_group": "金融與異常測試", "role": "anomaly_discontinuity"},
    {"stock_id": "1904", "name": "測試零量", "industry": "電子零組件業", "precise_group": "金融與異常測試", "role": "anomaly_zero_vol"},
    {"stock_id": "1905", "name": "測試過期", "industry": "電子零組件業", "precise_group": "金融與異常測試", "role": "anomaly_stale"},
)

ADJUSTED_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS kline_adjusted_research (
    stock_id TEXT NOT NULL,
    date TEXT NOT NULL,
    adj_close REAL,
    dividend REAL,
    split_ratio REAL,
    PRIMARY KEY (stock_id, date)
)
"""

_PROTOTYPE_CACHE_DIR: Path | None = None
_PROTOTYPE_CACHE: dict[tuple[Any, ...], tuple[Path, dict[str, Any]]] = {}


def _cleanup_prototype_cache() -> None:
    global _PROTOTYPE_CACHE_DIR
    if _PROTOTYPE_CACHE_DIR is not None and _PROTOTYPE_CACHE_DIR.exists():
        shutil.rmtree(_PROTOTYPE_CACHE_DIR, ignore_errors=True)
        _PROTOTYPE_CACHE_DIR = None


atexit.register(_cleanup_prototype_cache)


@dataclass
class SyntheticMarketFixture:
    """Metadata bundle returned by create_market_fixture_db."""

    db_path: Path
    as_of: str
    trading_dates: list[str]
    stock_ids: list[str]
    stock_groups: dict[str, str]
    special_dates: dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Strict 3-Layer Schema Initialization & Clean WAL Flushing
# ---------------------------------------------------------------------------

def initialize_three_layer_schema(
    db_path: Path,
    *,
    include_adjusted: bool = True,
) -> None:
    """Create all repository tables using strict 3-layer public initializers."""
    import backend.models  # noqa: F401 - registers all 7 ORM models on Base.metadata
    from backend.database import Base
    from backend.services.db_migrations import run_migrations
    from backend.services.pattern_backtester import ensure_pattern_backtest_tables
    from backend.services.pattern_ranker import ensure_pattern_rank_tables
    from backend.services.strategy_lab import ensure_strategy_lab_table

    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False},
    )
    try:
        # Layer A: ORM models (7 core tables)
        Base.metadata.create_all(bind=engine)
        # Layer B: Migration DDL (26+ tables including stock_theme_cache, valuation_snapshot v2, etf_basic/holdings)
        run_migrations(engine)
        # Layer C: Service-lazy & M2 adjusted research tables
        SessionMaker = sessionmaker(bind=engine, autoflush=False, autocommit=False)
        db = SessionMaker()
        try:
            ensure_pattern_rank_tables(db)
            ensure_pattern_backtest_tables(db)
            ensure_strategy_lab_table(db)
            if include_adjusted:
                db.execute(text(ADJUSTED_TABLE_DDL))
                db.commit()
        finally:
            db.close()
    finally:
        engine.dispose()


def finalize_sqlite_file(db_path: Path, *, leave_active_wal: bool = False) -> None:
    """Flush WAL cleanly to DELETE mode (zero sidecars) or leave active WAL when requested."""
    p = Path(db_path)
    wal_path = Path(f"{p}-wal")
    shm_path = Path(f"{p}-shm")

    if leave_active_wal:
        stage_db = Path(f"{p}.walstage")
        stage_wal = Path(f"{p}.walstage-wal")
        stage_shm = Path(f"{p}.walstage-shm")
        for st in (stage_db, stage_wal, stage_shm):
            if st.exists():
                st.unlink()

        conn1 = sqlite3.connect(str(p))
        conn2: sqlite3.Connection | None = None
        try:
            conn1.execute("PRAGMA journal_mode=WAL")
            conn1.execute("PRAGMA wal_autocheckpoint=0")
            # Hold an open read transaction on a second connection so SQLite cannot checkpoint WAL
            conn2 = sqlite3.connect(str(p), isolation_level=None)
            conn2.execute("BEGIN")
            conn2.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
            # Perform a deterministic metadata touch inside WAL mode so a non-empty -wal exists
            conn1.execute(
                "INSERT OR REPLACE INTO alert_log (id, created_at, alert_type, stock_id, message, sent) "
                "VALUES (999999, '2026-06-30 15:00:00', 'wal_marker', '8358', 'active_wal_fixture', '0')"
            )
            conn1.commit()
            if not wal_path.is_file() or wal_path.stat().st_size <= 0:
                raise RuntimeError(f"Failed to materialize non-empty WAL file for {p}")
            shutil.copy2(p, stage_db)
            shutil.copy2(wal_path, stage_wal)
            if shm_path.is_file():
                shutil.copy2(shm_path, stage_shm)
        except Exception:
            for st in (stage_db, stage_wal, stage_shm):
                if st.exists():
                    st.unlink()
            raise
        finally:
            if conn2 is not None:
                try:
                    conn2.execute("ROLLBACK")
                except Exception:
                    pass
                conn2.close()
            conn1.close()

        os.replace(stage_db, p)
        os.replace(stage_wal, wal_path)
        if stage_shm.is_file():
            os.replace(stage_shm, shm_path)

        # Warm up with a single read-only open so SQLite stabilizes wal-index (-shm) read-marks
        # and subsequent ?mode=ro readers leave all three files (db, -wal, -shm) byte-identical.
        warm = sqlite3.connect(f"{p.resolve().as_uri()}?mode=ro", uri=True)
        try:
            warm.execute("PRAGMA query_only=ON")
            warm.execute("SELECT 1 FROM alert_log LIMIT 1").fetchall()
        finally:
            warm.close()

        if not wal_path.is_file() or wal_path.stat().st_size <= 0:
            raise RuntimeError(f"Expected non-empty active WAL file after finalization: {wal_path}")
        return

    conn = sqlite3.connect(str(p))
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.commit()
    finally:
        conn.close()

    for sidecar in (wal_path, shm_path):
        if sidecar.exists():
            sidecar.unlink()


def create_empty_schema_db(tmp_dir: str | Path, *, filename: str = "empty_schema.db") -> Path:
    """Create a 3-layer schema-complete SQLite DB with 0 rows in every table."""
    dest_dir = Path(tmp_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    db_path = dest_dir / filename
    initialize_three_layer_schema(db_path, include_adjusted=True)
    finalize_sqlite_file(db_path, leave_active_wal=False)
    return db_path


# ---------------------------------------------------------------------------
# Technical Indicator Computation (Strictly Trailing, Float64)
# ---------------------------------------------------------------------------

def _compute_trailing_indicators(
    highs: np.ndarray,
    lows: np.ndarray,
    closes: np.ndarray,
) -> dict[str, np.ndarray]:
    """Compute strictly trailing MA20, MA20 slope %, Bollinger bands, and 9-day KD."""
    n = len(closes)
    s_close = pd.Series(closes, dtype=np.float64)
    ma20 = s_close.rolling(20, min_periods=20).mean().to_numpy(dtype=np.float64)
    std20 = s_close.rolling(20, min_periods=20).std(ddof=1).to_numpy(dtype=np.float64)
    boll_mid = ma20.copy()
    boll_upper = ma20 + 2.0 * std20
    boll_lower = ma20 - 2.0 * std20

    ma20_slope_pct = np.full(n, np.nan, dtype=np.float64)
    prev_ma20 = np.roll(ma20, 1)
    prev_ma20[0] = np.nan
    valid_slope = np.isfinite(ma20) & np.isfinite(prev_ma20) & (prev_ma20 > 0.0)
    ma20_slope_pct[valid_slope] = (ma20[valid_slope] / prev_ma20[valid_slope] - 1.0) * 100.0

    # 9-day stochastic K/D (strictly trailing)
    s_high = pd.Series(highs, dtype=np.float64)
    s_low = pd.Series(lows, dtype=np.float64)
    hh9 = s_high.rolling(9, min_periods=1).max().to_numpy(dtype=np.float64)
    ll9 = s_low.rolling(9, min_periods=1).min().to_numpy(dtype=np.float64)
    kd_k = np.full(n, 50.0, dtype=np.float64)
    kd_d = np.full(n, 50.0, dtype=np.float64)
    k_val = 50.0
    d_val = 50.0
    for i in range(n):
        span = hh9[i] - ll9[i]
        rsv = ((closes[i] - ll9[i]) / span * 100.0) if span > 1e-9 else 50.0
        k_val = (2.0 / 3.0) * k_val + (1.0 / 3.0) * rsv
        d_val = (2.0 / 3.0) * d_val + (1.0 / 3.0) * k_val
        kd_k[i] = k_val
        kd_d[i] = d_val

    return {
        "ma20": ma20,
        "ma20_slope_pct": ma20_slope_pct,
        "boll_upper": boll_upper,
        "boll_mid": boll_mid,
        "boll_lower": boll_lower,
        "kd_k": kd_k,
        "kd_d": kd_d,
    }


def _nan_to_none(val: float) -> float | None:
    return None if not math.isfinite(val) else round(float(val), 4)


# ---------------------------------------------------------------------------
# Multi-Regime OHLCV Series Generator (Fires ALL 9 Strategy Lab Families)
# ---------------------------------------------------------------------------

def _market_regime_phase(dt: pd.Timestamp) -> str:
    """Deterministic annual regime cycle ensuring bull, bear, and range every year."""
    m = dt.month
    if m in (3, 4):
        return "bear"
    if m == 5:
        return "range"
    return "bull"


def _generate_stock_ohlcv(
    spec: dict[str, str],
    dates: pd.DatetimeIndex,
    stock_idx: int,
    rng: np.random.Generator,
    *,
    include_anomalies: bool,
) -> dict[str, Any]:
    """Generate realistic multi-regime daily OHLCV + volume (lots) + ex-div metadata."""
    n = len(dates)
    role = spec["role"]
    sid = spec["stock_id"]
    base_price = 80.0 + (stock_idx % 8) * 18.0
    if sid == "8358":
        base_price = 95.0
    elif sid == "2330":
        base_price = 320.0
    elif sid == "2603":
        base_price = 140.0

    closes = np.empty(n, dtype=np.float64)
    opens = np.empty(n, dtype=np.float64)
    highs = np.empty(n, dtype=np.float64)
    lows = np.empty(n, dtype=np.float64)
    volumes = np.empty(n, dtype=np.int64)
    dividends = np.zeros(n, dtype=np.float64)
    split_ratios = np.ones(n, dtype=np.float64)

    ex_div_indices: list[int] = []
    limit_up_indices: list[int] = []
    limit_down_indices: list[int] = []
    discontinuity_indices: list[int] = []
    zero_vol_indices: list[int] = []
    null_ohlc_indices: list[int] = []

    price = base_price
    base_vol = 2400 + (stock_idx % 5) * 400

    for i, ts in enumerate(dates):
        phase = _market_regime_phase(ts)
        # Base regime drift + idiosyncratic noise
        if role == "leader":
            drift = 0.00145 if phase == "bull" else (-0.0018 if phase == "bear" else 0.0002)
            noise = rng.normal(0.0, 0.0065)
            ret = drift + noise
            # Up days have moderately higher volume -> positive signed_volume20
            vol_mult = 1.22 if ret >= 0 else 0.78
        elif role == "squeeze":
            drift = 0.00085 if phase == "bull" else (-0.0022 if phase == "bear" else 0.00005)
            noise = rng.normal(0.0, 0.0055)
            ret = drift + noise
            vol_mult = 1.05 if ret >= 0 else 0.90
        elif role in ("shipping_exdiv", "high_risk", "next_day_pressure", "bearish_pattern"):
            drift = 0.00055 if phase == "bull" else (-0.0028 if phase == "bear" else -0.0001)
            noise = rng.normal(0.0, 0.0080)
            ret = drift + noise
            vol_mult = 1.05 if ret >= 0 else 0.95
        elif role == "floor_reversal":
            drift = 0.00050 if phase == "bull" else (-0.0032 if phase == "bear" else -0.0001)
            noise = rng.normal(0.0, 0.0075)
            ret = drift + noise
            vol_mult = 1.0
        else:
            drift = 0.00060 if phase == "bull" else (-0.0020 if phase == "bear" else 0.0001)
            noise = rng.normal(0.0, 0.0065)
            ret = drift + noise
            vol_mult = 1.0

        ret = float(np.clip(ret, -0.065, 0.065))
        prev_c = price
        price = max(25.0, prev_c * (1.0 + ret))
        o = prev_c * (1.0 + float(np.clip(rng.normal(0.0, 0.0025), -0.015, 0.015)))
        c = price
        hi = max(o, c) * (1.0 + abs(float(rng.normal(0.004, 0.002))))
        lo = min(o, c) * (1.0 - abs(float(rng.normal(0.004, 0.002))))
        vol = int(max(1200, base_vol * vol_mult * rng.uniform(0.88, 1.12)))

        opens[i] = o
        highs[i] = hi
        lows[i] = lo
        closes[i] = c
        volumes[i] = vol

    # ------------------------------------------------------------------
    # Inject deterministic strategy episodes across 2020-2026 so ALL 9
    # Strategy Lab families have abundant train (<=2023) & OOS (2024-2026)
    # trades with clean forward follow-through.
    # ------------------------------------------------------------------
    offset = (stock_idx * 7) % 19

    # 1) Leaders: periodic breakout + MA20 pullback + 5d trend-filtered reversion + persistent near-high
    if role == "leader":
        # Every ~58 bars starting at bar 70, create either a pullback+breakout or 5d reversion episode
        pos = 68 + offset
        ep_num = 0
        while pos < n - 32:
            ts = dates[pos]
            if _market_regime_phase(ts) == "bull":
                ep_kind = ep_num % 3
                if ep_kind == 0:
                    # 5-bar short-term dip (-6.2%) in uptrend -> fires trend_filtered_reversion (base + deep)
                    start_p = closes[pos - 1]
                    for k, frac in enumerate((-0.014, -0.014, -0.013, -0.012, -0.011)):
                        idx = pos + k
                        c_new = closes[idx - 1] * (1.0 + frac)
                        opens[idx] = closes[idx - 1] * 0.999
                        closes[idx] = c_new
                        highs[idx] = max(opens[idx], c_new) * 1.005
                        lows[idx] = min(opens[idx], c_new) * 0.995
                        volumes[idx] = int(base_vol * 0.85)
                    # Clean recovery over next 10 bars (positive OOS expectancy)
                    for k in range(5, 16):
                        idx = pos + k
                        c_new = closes[idx - 1] * 1.0105
                        opens[idx] = closes[idx - 1] * 1.002
                        closes[idx] = c_new
                        highs[idx] = c_new * 1.006
                        lows[idx] = opens[idx] * 0.996
                        volumes[idx] = int(base_vol * 1.25)
                    # Re-anchor remaining bars cleanly to avoid discontinuity jumps
                    if pos + 16 < n:
                        scale = closes[pos + 15] / max(closes[pos + 16], 1e-6) * 1.001
                        opens[pos + 16 :] *= scale
                        highs[pos + 16 :] *= scale
                        lows[pos + 16 :] *= scale
                        closes[pos + 16 :] *= scale
                elif ep_kind == 1:
                    # Gentle 3-bar pullback to MA20 on low volume (vol_ratio ~ 0.72), green close >= open
                    # -> fires ma20_pullback (base, confirmed, hold20)
                    ma20_ref = float(np.mean(closes[pos - 20 : pos]))
                    target_c = ma20_ref * 1.008
                    for k in range(3):
                        idx = pos + k
                        w = (k + 1) / 3.0
                        c_new = closes[pos - 1] * (1.0 - w) + target_c * w
                        opens[idx] = c_new * 0.995
                        closes[idx] = c_new
                        highs[idx] = c_new * 1.005
                        lows[idx] = opens[idx] * 0.995
                        volumes[idx] = int(base_vol * 0.70)
                    # Follow-through bounce
                    for k in range(3, 14):
                        idx = pos + k
                        c_new = closes[idx - 1] * 1.009
                        opens[idx] = closes[idx - 1] * 1.001
                        closes[idx] = c_new
                        highs[idx] = c_new * 1.006
                        lows[idx] = opens[idx] * 0.996
                        volumes[idx] = int(base_vol * 1.28)
                    if pos + 14 < n:
                        scale = closes[pos + 13] / max(closes[pos + 14], 1e-6) * 1.001
                        opens[pos + 14 :] *= scale
                        highs[pos + 14 :] *= scale
                        lows[pos + 14 :] *= scale
                        closes[pos + 14 :] *= scale
                else:
                    # 60-day high breakout bar (+2.8%, vol_ratio ~ 1.85)
                    # -> fires breakout (all 4 variants) & annual_high_proximity (base + tight)
                    prior60_hi = float(np.max(highs[max(0, pos - 60) : pos]))
                    c_new = max(closes[pos - 1] * 1.028, prior60_hi * 1.008)
                    c_new = min(c_new, closes[pos - 1] * 1.045)
                    opens[pos] = closes[pos - 1] * 1.004
                    closes[pos] = c_new
                    highs[pos] = c_new * 1.006
                    lows[pos] = opens[pos] * 0.996
                    volumes[pos] = int(base_vol * 1.90)
                    for k in range(1, 15):
                        idx = pos + k
                        c_step = closes[idx - 1] * 1.0065
                        opens[idx] = closes[idx - 1] * 1.001
                        closes[idx] = c_step
                        highs[idx] = c_step * 1.005
                        lows[idx] = opens[idx] * 0.996
                        volumes[idx] = int(base_vol * 1.22)
                    if pos + 15 < n:
                        scale = closes[pos + 14] / max(closes[pos + 15], 1e-6) * 1.001
                        opens[pos + 15 :] *= scale
                        highs[pos + 15 :] *= scale
                        lows[pos + 15 :] *= scale
                        closes[pos + 15 :] *= scale
                ep_num += 1
                pos += 52
            else:
                pos += 15

    # 2) Squeeze group: periodic narrow-band coil + high-slope breakout (fires boll_squeeze_base & confirmed & hold20!)
    if role == "squeeze":
        pos = 65 + (stock_idx % 5) * 6
        while pos < n - 35:
            if _market_regime_phase(dates[pos + 19]) == "bull":
                # 19-bar smooth upward coil (+0.19%/bar -> prev_boll_width_pct ~ 4.1% < 5.0%)
                start_p = closes[pos - 1]
                cur = start_p
                for k in range(19):
                    idx = pos + k
                    cur = cur * 1.0019
                    opens[idx] = cur * 0.9992
                    closes[idx] = cur
                    highs[idx] = cur * 1.0025
                    lows[idx] = cur * 0.9975
                    volumes[idx] = int(base_vol * 0.90)
                # Bar pos+19: +4.9% breakout (ma20_slope_pct ~ 0.43% >= 0.40%, vol_ratio ~ 2.0)
                brk = pos + 19
                c_brk = cur * 1.049
                opens[brk] = cur * 1.005
                closes[brk] = c_brk
                highs[brk] = c_brk * 1.005
                lows[brk] = opens[brk] * 0.997
                volumes[brk] = int(base_vol * 2.05)
                # Follow-through drift
                for k in range(1, 14):
                    idx = brk + k
                    c_step = closes[idx - 1] * 1.006
                    opens[idx] = closes[idx - 1] * 1.001
                    closes[idx] = c_step
                    highs[idx] = c_step * 1.005
                    lows[idx] = opens[idx] * 0.996
                    volumes[idx] = int(base_vol * 1.15)
                if brk + 14 < n:
                    scale = closes[brk + 13] / max(closes[brk + 14], 1e-6) * 1.001
                    opens[brk + 14 :] *= scale
                    highs[brk + 14 :] *= scale
                    lows[brk + 14 :] *= scale
                    closes[brk + 14 :] *= scale
                pos += 58
            else:
                pos += 14

    # 3) Shipping / High-risk / Bearish group: periodic blow-off rallies + distribution red candles
    if role in ("shipping_exdiv", "high_risk", "next_day_pressure", "bearish_pattern"):
        pos = 62 + (stock_idx % 5) * 5
        while pos < n - 30:
            # 4-day rally (+14.5%) then day 5 high-volume red candle (close < open, ret5 >= 11%)
            for k in range(4):
                idx = pos + k
                c_step = closes[idx - 1] * 1.035
                opens[idx] = closes[idx - 1] * 1.005
                closes[idx] = c_step
                highs[idx] = c_step * 1.008
                lows[idx] = opens[idx] * 0.996
                volumes[idx] = int(base_vol * 1.15)
            d5 = pos + 4
            opens[d5] = closes[d5 - 1] * 1.022
            closes[d5] = closes[d5 - 1] * 0.978  # close < open, still +12.2% vs pos-1
            highs[d5] = opens[d5] * 1.008
            lows[d5] = closes[d5] * 0.993
            volumes[d5] = int(base_vol * 2.25)
            # Subsequent 5-day selloff -> positive avoidance return
            for k in range(1, 7):
                idx = d5 + k
                c_step = closes[idx - 1] * 0.985
                opens[idx] = closes[idx - 1] * 0.998
                closes[idx] = c_step
                highs[idx] = opens[idx] * 1.004
                lows[idx] = c_step * 0.994
                volumes[idx] = int(base_vol * 1.05)
            if d5 + 7 < n:
                scale = closes[d5 + 6] / max(closes[d5 + 7], 1e-6)
                opens[d5 + 7 :] *= scale
                highs[d5 + 7 :] *= scale
                lows[d5 + 7 :] *= scale
                closes[d5 + 7 :] *= scale
            pos += 54

    # 4) Floor reversal episodes during bear/range phases (Group D 2881/2882 + Group B/C helpers)
    if role in ("floor_reversal", "squeeze", "bearish_pattern"):
        pos = 155 + (stock_idx % 4) * 5
        while pos < n - 30:
            if _market_regime_phase(dates[pos]) in ("bear", "range"):
                # 6-bar sharp washout pushing ma20_gap well below own 10th percentile
                for k in range(5):
                    idx = pos + k
                    c_step = closes[idx - 1] * 0.978
                    opens[idx] = closes[idx - 1] * 0.997
                    closes[idx] = c_step
                    highs[idx] = opens[idx] * 1.004
                    lows[idx] = c_step * 0.994
                    volumes[idx] = int(base_vol * 1.10)
                # Climax bar: red candle (-2.5%), 2.5x volume, holding above prior20_low*0.93
                clx = pos + 5
                prior20_lo = float(np.min(lows[max(0, clx - 20) : clx]))
                c_clx = max(closes[clx - 1] * 0.975, prior20_lo * 0.945)
                opens[clx] = c_clx * 1.018
                closes[clx] = c_clx
                highs[clx] = opens[clx] * 1.005
                lows[clx] = c_clx * 0.994
                volumes[clx] = int(base_vol * 2.55)
                # 15-bar mean-reversion recovery
                for k in range(1, 16):
                    idx = clx + k
                    c_step = closes[idx - 1] * 1.011
                    opens[idx] = closes[idx - 1] * 1.001
                    closes[idx] = c_step
                    highs[idx] = c_step * 1.006
                    lows[idx] = opens[idx] * 0.996
                    volumes[idx] = int(base_vol * 1.05)
                if clx + 16 < n:
                    scale = closes[clx + 15] / max(closes[clx + 16], 1e-6)
                    opens[clx + 16 :] *= scale
                    highs[clx + 16 :] *= scale
                    lows[clx + 16 :] *= scale
                    closes[clx + 16 :] *= scale
                pos += 40
            else:
                pos += 12

    # 5) Ex-dividend -10.20% overnight raw gaps on 2603 & 2609 (exact 2603-style event)
    if role == "shipping_exdiv":
        target_exdiv_dates = ("2024-06-18", "2025-06-17", "2026-06-17")
        date_strs = [ts.strftime("%Y-%m-%d") for ts in dates]
        for ex_str in target_exdiv_dates:
            # Find exact date or next available business date
            idx = next((j for j, ds in enumerate(date_strs) if ds >= ex_str), None)
            if idx is not None and 5 < idx < n - 3:
                prev_c = closes[idx - 1]
                cash_div = round(prev_c * 0.102, 4)
                dividends[idx] = cash_div
                # Raw OHLC drops -10.20% overnight and continues from new raw level
                drop_factor = 1.0 - 0.102
                opens[idx:] *= drop_factor
                highs[idx:] *= drop_factor
                lows[idx:] *= drop_factor
                closes[idx:] *= drop_factor
                # Keep ex-div bar cleanly near -10.2% from prev close
                opens[idx] = prev_c * drop_factor
                closes[idx] = prev_c * drop_factor * 1.002
                highs[idx] = closes[idx] * 1.005
                lows[idx] = opens[idx] * 0.995
                ex_div_indices.append(idx)

    # 6) Controlled Anomaly Fixtures (1901..1905)
    if include_anomalies:
        if role == "anomaly_limit_up" and n > 200:
            # Place breakout signal in the bull regime (n - 121 avoids the synthetic Mar-Apr
            # bear trough and Taiwan-illegal >10% jump), then limit-up locked t+1 open
            sig_idx = n - 121
            prior60_hi = float(np.max(highs[max(0, sig_idx - 60) : sig_idx]))
            c_sig = max(closes[sig_idx - 1] * 1.03, prior60_hi * 1.01)
            opens[sig_idx] = closes[sig_idx - 1] * 1.005
            closes[sig_idx] = c_sig
            highs[sig_idx] = c_sig * 1.005
            lows[sig_idx] = opens[sig_idx] * 0.997
            volumes[sig_idx] = int(base_vol * 2.2)
            lu = sig_idx + 1
            lu_price = round(c_sig * 1.10, 2)
            opens[lu] = lu_price
            highs[lu] = lu_price
            lows[lu] = lu_price
            closes[lu] = lu_price
            volumes[lu] = int(base_vol * 0.4)
            limit_up_indices.append(lu)
            if lu + 1 < n:
                scale = lu_price / max(closes[lu + 1], 1e-6)
                opens[lu + 1 :] *= scale
                highs[lu + 1 :] *= scale
                lows[lu + 1 :] *= scale
                closes[lu + 1 :] *= scale
        elif role == "anomaly_limit_down" and n > 200:
            ld = n - 35
            ld_price = round(closes[ld - 1] * 0.90, 2)
            opens[ld] = ld_price
            highs[ld] = ld_price
            lows[ld] = ld_price
            closes[ld] = ld_price
            volumes[ld] = int(base_vol * 0.35)
            limit_down_indices.append(ld)
            if ld + 1 < n:
                scale = ld_price / max(closes[ld + 1], 1e-6)
                opens[ld + 1 :] *= scale
                highs[ld + 1 :] *= scale
                lows[ld + 1 :] *= scale
                closes[ld + 1 :] *= scale
        elif role == "anomaly_discontinuity" and n > 300:
            # +42% raw jump > 35% discontinuity threshold
            j_idx = n - 120
            jump_factor = 1.42
            opens[j_idx:] *= jump_factor
            highs[j_idx:] *= jump_factor
            lows[j_idx:] *= jump_factor
            closes[j_idx:] *= jump_factor
            discontinuity_indices.append(j_idx)
            # Recent discontinuity (< 10 bars before end) -> triggers research_quality='quarantined'
            recent_j = n - 6
            opens[recent_j:] *= 1.40
            highs[recent_j:] *= 1.40
            lows[recent_j:] *= 1.40
            closes[recent_j:] *= 1.40
            discontinuity_indices.append(recent_j)
        elif role == "anomaly_zero_vol" and n > 100:
            zero_vol_indices.extend([n - 25, n - 12])
            null_ohlc_indices.extend([n - 18])

    # 7) Final-date (as_of) crisp screener & pattern signatures so every screener returns real hits
    last = n - 1
    if role == "leader" and n > 120:
        # Ensure strong breakout + elevated volume + upward MA20 on as_of for triple_confirmation & rising_storm
        prior_hi = float(np.max(highs[max(0, last - 105) : last - 4]))
        target_c = max(closes[last - 1] * 1.022, prior_hi * 1.005)
        target_c = min(target_c, closes[last - 1] * 1.042)
        opens[last] = closes[last - 1] * 1.004
        closes[last] = target_c
        highs[last] = target_c * 1.006
        lows[last] = opens[last] * 0.996
        volumes[last] = int(max(2400, np.mean(volumes[last - 20 : last]) * 1.45))
    elif role == "squeeze" and sid in ("2454", "3017") and n > 50:
        # Crisp bullish engulfing at bottom of 20-bar range -> fires pattern_ranker bullish
        local_low = float(np.min(lows[last - 20 : last - 1]))
        c_prev = local_low * 1.005
        o_prev = c_prev * 1.028
        opens[last - 1] = o_prev
        closes[last - 1] = c_prev
        highs[last - 1] = o_prev * 1.004
        lows[last - 1] = c_prev * 0.996
        opens[last] = c_prev * 0.992
        closes[last] = o_prev * 1.015
        highs[last] = closes[last] * 1.005
        lows[last] = opens[last] * 0.995
        volumes[last] = int(np.mean(volumes[last - 20 : last]) * 1.95)
    elif role == "bearish_pattern" and n > 50:
        # Crisp bearish engulfing at top of 20-bar range -> fires pattern_ranker bearish
        local_hi = float(np.max(highs[last - 20 : last - 1]))
        c_prev = local_hi * 0.998
        o_prev = c_prev * 0.972
        opens[last - 1] = o_prev
        closes[last - 1] = c_prev
        highs[last - 1] = c_prev * 1.003
        lows[last - 1] = o_prev * 0.996
        opens[last] = c_prev * 1.008
        closes[last] = o_prev * 0.985
        highs[last] = opens[last] * 1.005
        lows[last] = closes[last] * 0.995
        volumes[last] = int(np.mean(volumes[last - 20 : last]) * 1.95)
    elif role == "high_risk" and n > 30:
        # 5-bar runup >= +14% -> triggers screening_high_risk cond_rise
        for k in range(5):
            idx = last - 4 + k
            c_step = closes[idx - 1] * 1.028
            opens[idx] = closes[idx - 1] * 1.004
            closes[idx] = c_step
            highs[idx] = c_step * 1.006
            lows[idx] = opens[idx] * 0.996
            volumes[idx] = int(base_vol * 1.2)
    elif role == "next_day_pressure" and n > 30:
        # +5.8% jump, 2.4x 5d volume, close_ratio ~ 0.90 -> triggers next_day_pressure_stocks
        prev_c = closes[last - 1]
        o = prev_c * 1.008
        c = prev_c * 1.058
        lo = prev_c * 1.002
        hi = prev_c * 1.064
        opens[last] = o
        closes[last] = c
        lows[last] = lo
        highs[last] = hi
        volumes[last] = int(np.mean(volumes[last - 6 : last]) * 2.45)

    # Compute strictly trailing indicators BEFORE dropping gap/stale rows or injecting zero-vol
    ind = _compute_trailing_indicators(highs, lows, closes)

    # Guarantee crisp KD golden cross on as_of for top leaders (8358, 2330) so seven_factors hits count_bull=5
    if sid in ("8358", "2330") and n >= 3:
        ind["kd_k"][last - 1] = 43.0
        ind["kd_d"][last - 1] = 47.0
        ind["kd_k"][last] = 56.0
        ind["kd_d"][last] = 49.0

    # Compute dividend-adjusted close backward-cumulatively (exact Yahoo-style total return)
    adj_closes = closes.copy()
    cum_factor = 1.0
    for i in range(n - 1, -1, -1):
        adj_closes[i] = closes[i] * cum_factor
        if dividends[i] > 0.0 and i > 0 and closes[i - 1] > 0.0:
            cum_factor *= max(0.01, 1.0 - dividends[i] / closes[i - 1])

    # Build row skip sets for gap & stale anomaly stocks
    skip_indices: set[int] = set()
    gap_start_date: str | None = None
    if include_anomalies and role == "anomaly_discontinuity" and n > 200:
        # Drop 15 consecutive business days (~21 calendar days > 14d gap threshold)
        g_start = n - 75
        for j in range(g_start, g_start + 15):
            skip_indices.add(j)
        gap_start_date = dates[g_start + 15].strftime("%Y-%m-%d")
    if include_anomalies and role == "anomaly_stale" and n > 30:
        # Drop last 12 business days (> 7 calendar days stale -> quarantined)
        for j in range(n - 12, n):
            skip_indices.add(j)

    kline_rows: list[tuple[Any, ...]] = []
    adj_rows: list[tuple[Any, ...]] = []
    for i, ts in enumerate(dates):
        if i in skip_indices:
            continue
        d_str = ts.strftime("%Y-%m-%d")
        if i in null_ohlc_indices:
            kline_rows.append(
                (d_str, sid, None, None, None, None, 0, None, None, None, None, None, None, None)
            )
            continue
        if i in zero_vol_indices:
            kline_rows.append(
                (
                    d_str,
                    sid,
                    round(float(opens[i]), 2),
                    round(float(highs[i]), 2),
                    round(float(lows[i]), 2),
                    round(float(closes[i]), 2),
                    0,
                    _nan_to_none(ind["kd_k"][i]),
                    _nan_to_none(ind["kd_d"][i]),
                    _nan_to_none(ind["boll_upper"][i]),
                    _nan_to_none(ind["boll_mid"][i]),
                    _nan_to_none(ind["boll_lower"][i]),
                    _nan_to_none(ind["ma20"][i]),
                    _nan_to_none(ind["ma20_slope_pct"][i]),
                )
            )
            continue
        kline_rows.append(
            (
                d_str,
                sid,
                round(float(opens[i]), 2),
                round(float(highs[i]), 2),
                round(float(lows[i]), 2),
                round(float(closes[i]), 2),
                int(volumes[i]),
                _nan_to_none(ind["kd_k"][i]),
                _nan_to_none(ind["kd_d"][i]),
                _nan_to_none(ind["boll_upper"][i]),
                _nan_to_none(ind["boll_mid"][i]),
                _nan_to_none(ind["boll_lower"][i]),
                _nan_to_none(ind["ma20"][i]),
                _nan_to_none(ind["ma20_slope_pct"][i]),
            )
        )
        adj_rows.append(
            (
                sid,
                d_str,
                round(float(adj_closes[i]), 4),
                round(float(dividends[i]), 4),
                round(float(split_ratios[i]), 4),
            )
        )

    return {
        "kline_rows": kline_rows,
        "adj_rows": adj_rows,
        "closes": closes,
        "volumes": volumes,
        "ex_div_dates": [dates[j].strftime("%Y-%m-%d") for j in ex_div_indices],
        "limit_up_dates": [dates[j].strftime("%Y-%m-%d") for j in limit_up_indices],
        "limit_down_dates": [dates[j].strftime("%Y-%m-%d") for j in limit_down_indices],
        "discontinuity_dates": [dates[j].strftime("%Y-%m-%d") for j in discontinuity_indices],
        "gap_date": gap_start_date,
        "zero_vol_dates": [dates[j].strftime("%Y-%m-%d") for j in zero_vol_indices],
        "null_ohlc_dates": [dates[j].strftime("%Y-%m-%d") for j in null_ohlc_indices],
    }


def _populate_full_market_db(
    db_path: Path,
    *,
    start_date: str,
    end_date: str,
    include_adjusted: bool,
    include_anomalies: bool,
    inst_days: int,
    chip_days: int,
    seed: int,
) -> dict[str, Any]:
    """Build a complete deterministic multi-year Taiwan market DB on disk."""
    initialize_three_layer_schema(db_path, include_adjusted=include_adjusted)
    rng = np.random.default_rng(seed)

    dates = pd.bdate_range(start=start_date, end=end_date)
    date_strs = [ts.strftime("%Y-%m-%d") for ts in dates]
    as_of_str = date_strs[-1]
    as_of_dt = date.fromisoformat(as_of_str)

    all_kline_rows: list[tuple[Any, ...]] = []
    all_adj_rows: list[tuple[Any, ...]] = []
    closes_by_sid: dict[str, np.ndarray] = {}
    vols_by_sid: dict[str, np.ndarray] = {}
    special_dates: dict[str, Any] = {
        "ex_div_dates": {},
        "limit_up_dates": [],
        "limit_down_dates": [],
        "discontinuity_dates": [],
        "zero_vol_dates": [],
        "null_ohlc_dates": [],
    }

    for idx, spec in enumerate(STOCK_SPECS):
        sid = spec["stock_id"]
        gen = _generate_stock_ohlcv(
            spec,
            dates,
            idx,
            rng,
            include_anomalies=include_anomalies,
        )
        all_kline_rows.extend(gen["kline_rows"])
        all_adj_rows.extend(gen["adj_rows"])
        closes_by_sid[sid] = gen["closes"]
        vols_by_sid[sid] = gen["volumes"]
        if gen["ex_div_dates"]:
            special_dates["ex_div_dates"][sid] = gen["ex_div_dates"]
        if gen["limit_up_dates"]:
            special_dates["limit_up_dates"].extend(gen["limit_up_dates"])
        if gen["limit_down_dates"]:
            special_dates["limit_down_dates"].extend(gen["limit_down_dates"])
        if gen["discontinuity_dates"]:
            special_dates["discontinuity_dates"].extend(gen["discontinuity_dates"])
        if gen["gap_date"]:
            special_dates["gap_date"] = gen["gap_date"]
        if gen["zero_vol_dates"]:
            special_dates["zero_vol_dates"].extend(gen["zero_vol_dates"])
        if gen["null_ohlc_dates"]:
            special_dates["null_ohlc_dates"].extend(gen["null_ohlc_dates"])

    # 1. stock_basic, stock_theme_cache, company_profile_cache
    stock_basic_rows = [
        (s["stock_id"], s["name"], s["industry"], "2010-01-04", "twse", as_of_str)
        for s in STOCK_SPECS
    ]
    theme_rows = [
        (
            s["stock_id"],
            s["name"],
            s["industry"],
            s["precise_group"],
            json.dumps([s["precise_group"], "台股研究"], ensure_ascii=False),
            as_of_str,
        )
        for s in STOCK_SPECS
    ]
    profile_rows = [
        (
            s["stock_id"],
            json.dumps({"stock_id": s["stock_id"], "name": s["name"]}, ensure_ascii=False),
            json.dumps(
                [
                    {
                        "theme": s["precise_group"],
                        "status": "confirmed" if s["role"] == "leader" else "qualification_and_ramp",
                        "source": "public_filing",
                    }
                ],
                ensure_ascii=False,
            ),
            "verified",
            as_of_str,
        )
        for s in STOCK_SPECS
    ]

    # 2. institutional_daily (last inst_days trading days; strictly SHARES = lots * 1000)
    inst_window = date_strs[-min(inst_days, len(date_strs)) :]
    inst_rows: list[tuple[Any, ...]] = []
    for spec in STOCK_SPECS:
        sid = spec["stock_id"]
        role = spec["role"]
        if role == "anomaly_stale":
            continue
        vols = vols_by_sid[sid]
        n_w = len(inst_window)
        for j, d_str in enumerate(inst_window):
            k_idx = len(date_strs) - n_w + j
            day_vol_lots = int(vols[k_idx])
            if role == "leader":
                # Foreign steady positive; Trust slight sell earlier then strong recent 5d entry
                f_buy_lots = 420 + (j % 5) * 30
                f_sell_lots = 120
                if j >= n_w - 5:
                    # Ensure 2-day trust net >= 12% of 2-day volume & positive 3d/5d vs prior 7d
                    t_buy_lots = max(380, int(day_vol_lots * 0.16))
                    t_sell_lots = 40
                elif j >= n_w - 12:
                    t_buy_lots = 30
                    t_sell_lots = 90
                else:
                    t_buy_lots = 160
                    t_sell_lots = 110
                d_buy_lots, d_sell_lots = 90, 60
            elif role == "high_risk":
                f_buy_lots, f_sell_lots = 80, 460
                t_buy_lots, t_sell_lots = 40, 260
                d_buy_lots, d_sell_lots = 30, 90
            elif role == "next_day_pressure":
                if j == n_w - 1:
                    # Huge spike on as_of: +950 lots (>= 500 & >= 2x prior 5d avg)
                    f_buy_lots, f_sell_lots = 700, 50
                    t_buy_lots, t_sell_lots = 350, 50
                    d_buy_lots, d_sell_lots = 100, 100
                else:
                    f_buy_lots, f_sell_lots = 120, 60
                    t_buy_lots, t_sell_lots = 60, 40
                    d_buy_lots, d_sell_lots = 40, 30
            else:
                f_buy_lots, f_sell_lots = 200 + (j % 4) * 20, 150
                t_buy_lots, t_sell_lots = 120, 100
                d_buy_lots, d_sell_lots = 50, 50

            inst_rows.append((d_str, sid, "Foreign_Investor", f_buy_lots * 1000, f_sell_lots * 1000))
            inst_rows.append((d_str, sid, "Investment_Trust", t_buy_lots * 1000, t_sell_lots * 1000))
            inst_rows.append((d_str, sid, "Dealer_Self", d_buy_lots * 1000, d_sell_lots * 1000))

    # 3. daily_chip (last chip_days trading days; strictly BOARD LOTS)
    chip_window = date_strs[-min(chip_days, len(date_strs)) :]
    chip_rows: list[tuple[Any, ...]] = []
    for spec in STOCK_SPECS:
        sid = spec["stock_id"]
        role = spec["role"]
        if role == "anomaly_stale":
            continue
        closes = closes_by_sid[sid]
        n_c = len(chip_window)
        for j, d_str in enumerate(chip_window):
            k_idx = len(date_strs) - n_c + j
            px = round(float(closes[k_idx]), 2)
            if role == "leader":
                # Concentrated accumulating branch '9200' (> 25% share, never flips next day)
                # + smaller buying branches + 1 selling branch '9600' so top10_buy/abs(top10_sell) > 2.0
                chip_rows.append((d_str, sid, "9200", "凱基台北主力", px, 650, 0))
                chip_rows.append((d_str, sid, "9201", "元大總公司", px, 280, 20))
                chip_rows.append((d_str, sid, "9202", "富邦建國", px, 180, 15))
                chip_rows.append((d_str, sid, "9600", "群益散戶", px, 20, 210))
                chip_rows.append((d_str, sid, "9601", "永豐敦南", px, 35, 110))
            elif role == "high_risk":
                chip_rows.append((d_str, sid, "9200", "凱基台北主力", px, 30, 520))
                chip_rows.append((d_str, sid, "9201", "元大總公司", px, 20, 310))
                chip_rows.append((d_str, sid, "9600", "群益散戶", px, 140, 30))
            else:
                chip_rows.append((d_str, sid, "9201", "元大總公司", px, 220, 90))
                chip_rows.append((d_str, sid, "9202", "富邦建國", px, 140, 80))
                chip_rows.append((d_str, sid, "9600", "群益散戶", px, 60, 120))

    branch_nature_rows = [
        ("9200", "凱基台北主力", "accumulate", 0.68, 12.0, "synthetic_accum"),
        ("9201", "元大總公司", "swing", 0.60, 8.0, "synthetic_swing"),
        ("9202", "富邦建國", "swing", 0.56, 6.0, "synthetic_swing"),
        ("9600", "群益散戶", "retail", 0.42, 4.0, "synthetic_retail"),
        ("9601", "永豐敦南", "retail", 0.45, 5.0, "synthetic_retail"),
    ]

    # 4. custodian_shareholders (16 weekly Fridays up to <= as_of; unit in SHARES)
    fridays = [ts.strftime("%Y-%m-%d") for ts in dates if ts.weekday() == 4][-16:]
    custodian_rows: list[tuple[Any, ...]] = []
    for spec in STOCK_SPECS:
        sid = spec["stock_id"]
        role = spec["role"]
        for w_idx, f_str in enumerate(fridays):
            if role == "leader":
                # Retail people falling, large holders rising, total falling -> bullish concentration
                small_p = 18000 - w_idx * 180
                small_pct = round(24.0 - w_idx * 0.25, 2)
                large_pct = round(58.0 + w_idx * 0.30, 2)
                total_p = 24000 - w_idx * 200
            elif role == "high_risk":
                # Retail people rising, total rising -> bearish distribution
                small_p = 14000 + w_idx * 260
                small_pct = round(20.0 + w_idx * 0.35, 2)
                large_pct = round(60.0 - w_idx * 0.35, 2)
                total_p = 19000 + w_idx * 300
            else:
                small_p = 15000 - (w_idx % 3) * 40
                small_pct = 22.0
                large_pct = 55.0
                total_p = 20000 - (w_idx % 3) * 50
            # Levels 1..5 (small), 15..16 (large), 17 (total)
            for lvl in ("1", "2", "3", "4", "5"):
                custodian_rows.append(
                    (f_str, sid, lvl, int(small_p // 5), round(small_pct / 5.0, 3), int(small_p * 200))
                )
            for lvl in ("15", "16"):
                custodian_rows.append(
                    (f_str, sid, lvl, 120, round(large_pct / 2.0, 3), 25_000_000)
                )
            custodian_rows.append((f_str, sid, "17", int(total_p), 100.0, 100_000_000))

    # 5. monthly_revenue (36 months in NT$ thousands) & quarterly_eps (16 quarters) & monthly_pe (36 months)
    rev_rows: list[tuple[Any, ...]] = []
    pe_rows: list[tuple[Any, ...]] = []
    cap_rows: list[tuple[Any, ...]] = []
    val_rows: list[tuple[Any, ...]] = []

    month_starts = pd.date_range(end=as_of_dt.replace(day=1), periods=36, freq="MS")
    for s_idx, spec in enumerate(STOCK_SPECS):
        sid = spec["stock_id"]
        role = spec["role"]
        last_close = float(closes_by_sid[sid][-1])
        for m_idx, mts in enumerate(month_starts):
            ym = mts.strftime("%Y-%m")
            y = int(mts.year)
            m = int(mts.month)
            base_rev_k = 1_200_000.0 + s_idx * 85_000.0 + m_idx * 15_000.0
            yoy = 22.5 + (m_idx % 6) if role in ("leader", "squeeze") else (8.0 if role != "high_risk" else -6.0)
            rev_rows.append((mts.strftime("%Y-%m-%d"), sid, round(base_rev_k, 1), y, m, round(yoy, 2), as_of_str))
            # Non-constant monthly_pe (oscillating 11..24 so high > low for robust_six_anchors)
            pe_val = 12.0 + ((m_idx * 7 + s_idx * 3) % 13)
            ttm_eps = round(max(1.5, last_close / pe_val), 3)
            pe_rows.append((ym, sid, round(last_close * (0.85 + 0.005 * m_idx), 2), ttm_eps, float(pe_val), as_of_str))

        cap_rows.append(
            ("2025-12-31", sid, 1_000_000_000.0, 1_010_000_000.0, "twse_mops", "https://mops.twse.com.tw", as_of_str)
        )
        # Clean valuation_snapshot for entry_signal baseline
        f_eps = round(last_close / 15.0, 2)
        val_rows.append(
            (
                sid,
                as_of_str,
                f_eps,
                "hybrid_ttm_rev",
                round(f_eps * 0.9, 2),
                round(f_eps * 1.1, 2),
                "high",
                3,
                f_eps,
                f_eps,
                11.0,
                13.0,
                15.0,
                18.0,
                22.0,
                round(f_eps * 11.0, 2),
                round(f_eps * 13.0, 2),
                round(f_eps * 15.0, 2),
                round(f_eps * 18.0, 2),
                round(f_eps * 22.0, 2),
                round(last_close, 2),
                "合理" if role != "high_risk" else "昂貴",
                "mid",
                "A" if role == "leader" else "B",
                45.0,
                36,
                "ok",
                as_of_str,
                "pe_band",
                "pe",
                "2026",
                "own_history",
                json.dumps([11.0, 13.0, 15.0, 18.0, 22.0, 25.0]),
                json.dumps([round(f_eps * x, 2) for x in (11.0, 13.0, 15.0, 18.0, 22.0, 25.0)]),
                8,
                "ok",
            )
        )

    eps_rows: list[tuple[Any, ...]] = []
    q_ends = (
        (1, 3, 31),
        (2, 6, 30),
        (3, 9, 30),
        (4, 12, 31),
    )
    for spec in STOCK_SPECS:
        sid = spec["stock_id"]
        role = spec["role"]
        for yr in range(2022, 2027):
            for q_num, q_mo, q_day in q_ends:
                q_dt = date(yr, q_mo, q_day)
                if q_dt > as_of_dt:
                    continue
                eps_val = 2.8 + 0.15 * q_num if role in ("leader", "squeeze") else 1.4
                eps_rows.append(
                    (q_dt.isoformat(), sid, round(eps_val, 3), round(eps_val * 0.98, 3), "mops", yr, q_num, as_of_str)
                )

    # 6. etf_basic (is_active=1 & is_active=0 REQUIRED JOIN) & etf_holdings (shares!)
    etf_basic_rows = [
        ("00999A", "主動台灣AI成長", "主動台灣AI成長ETF", "統一投信", "equity", 1, 1, "2024-05-01", 500_000_000.0, as_of_str),
        ("0050", "元大台灣50", "元大台灣卓越50ETF", "元大投信", "equity", 0, 1, "2003-06-30", 800_000_000.0, as_of_str),
    ]
    etf_dates = date_strs[-10:]
    etf_holdings_rows: list[tuple[Any, ...]] = []
    held_leaders = [s for s in STOCK_SPECS if s["role"] in ("leader", "squeeze")][:10]
    for e_idx, d_str in enumerate(etf_dates):
        for h_idx, spec in enumerate(held_leaders):
            sid = spec["stock_id"]
            # Non-zero increasing shares for first 8 stocks, decreasing for last 2 (both buys & sells!)
            if h_idx < 8:
                shares_active = (4_000_000 + h_idx * 300_000) + e_idx * 150_000
            else:
                shares_active = (5_500_000 + h_idx * 100_000) - e_idx * 180_000
            weight_active = round(max(2.0, 12.0 - h_idx * 0.8 + (0.05 if h_idx < 8 else -0.05) * e_idx), 3)
            etf_holdings_rows.append(
                (d_str, "00999A", sid, spec["name"], weight_active, float(shares_active), as_of_str)
            )
            shares_passive = (12_000_000 + h_idx * 500_000) + (e_idx % 3) * 50_000
            weight_passive = round(max(1.5, 11.0 - h_idx * 0.7), 3)
            etf_holdings_rows.append(
                (d_str, "0050", sid, spec["name"], weight_passive, float(shares_passive), as_of_str)
            )

    conn = sqlite3.connect(str(db_path))
    try:
        conn.executemany(
            "INSERT OR REPLACE INTO stock_basic (stock_id, name, industry, list_date, type, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            stock_basic_rows,
        )
        conn.executemany(
            "INSERT OR REPLACE INTO stock_theme_cache (stock_id, name, industry, precise_group, hot_tags, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            theme_rows,
        )
        conn.executemany(
            "INSERT OR REPLACE INTO company_profile_cache (stock_id, profile_json, themes_json, source_status, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            profile_rows,
        )
        conn.executemany(
            "INSERT OR REPLACE INTO kline_technical "
            "(date, stock_id, open, high, low, close, volume, kd_k, kd_d, boll_upper, boll_mid, boll_lower, ma20, ma20_slope_pct) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            all_kline_rows,
        )
        if include_adjusted and all_adj_rows:
            conn.executemany(
                "INSERT OR REPLACE INTO kline_adjusted_research (stock_id, date, adj_close, dividend, split_ratio) "
                "VALUES (?, ?, ?, ?, ?)",
                all_adj_rows,
            )
        conn.executemany(
            "INSERT OR REPLACE INTO institutional_daily (date, stock_id, name, buy, sell) VALUES (?, ?, ?, ?, ?)",
            inst_rows,
        )
        conn.executemany(
            "INSERT OR REPLACE INTO daily_chip (date, stock_id, securities_trader_id, securities_trader, price, buy, sell) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            chip_rows,
        )
        conn.executemany(
            "INSERT OR REPLACE INTO branch_point_nature "
            "(securities_trader_id, securities_trader, nature, win_rate, avg_hold_days, note) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            branch_nature_rows,
        )
        conn.executemany(
            "INSERT OR REPLACE INTO custodian_shareholders "
            "(date, stock_id, holding_shares_level, people, percent, unit) VALUES (?, ?, ?, ?, ?, ?)",
            custodian_rows,
        )
        conn.executemany(
            "INSERT OR REPLACE INTO monthly_revenue "
            "(date, stock_id, revenue, revenue_year, revenue_month, yoy_pct, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            rev_rows,
        )
        conn.executemany(
            "INSERT OR REPLACE INTO quarterly_eps "
            "(date, stock_id, eps_basic, eps_diluted, source, year, quarter, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            eps_rows,
        )
        conn.executemany(
            "INSERT OR REPLACE INTO monthly_pe (ym, stock_id, close_avg, ttm_eps, pe, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            pe_rows,
        )
        conn.executemany(
            "INSERT OR REPLACE INTO stock_capital_snapshot "
            "(date, stock_id, issued_common_shares, diluted_shares, source_name, source_url, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            cap_rows,
        )
        conn.executemany(
            "INSERT OR REPLACE INTO valuation_snapshot "
            "(stock_id, as_of, forecast_eps, forecast_method, forecast_low_eps, forecast_high_eps, "
            "forecast_confidence, forecast_signal_count, ttm_eps, annual_eps_est, "
            "pe_q1, pe_q2, pe_q3, pe_q4, pe_q5, price_b1, price_b2, price_b3, price_b4, price_b5, "
            "current_close, tier, cycle_tier, eps_grade, pe_percentile, months_covered, status, updated_at, "
            "valuation_method, band_metric, target_period, band_source, anchor_values_json, price_anchors_json, "
            "peer_count, status_reason) "
            "VALUES (" + ",".join(["?"] * 36) + ")",
            val_rows,
        )
        conn.executemany(
            "INSERT OR REPLACE INTO etf_basic "
            "(etf_id, name, full_name, issuer, fund_type, is_active, is_domestic, listed_date, units_outstanding, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            etf_basic_rows,
        )
        conn.executemany(
            "INSERT OR REPLACE INTO etf_holdings "
            "(date, etf_id, stock_id, stock_name, weight_pct, shares, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            etf_holdings_rows,
        )
        conn.commit()
    finally:
        conn.close()

    special_dates["friday_tdcc_date"] = fridays[-1] if fridays else None
    special_dates["as_of"] = as_of_str
    return {
        "as_of": as_of_str,
        "trading_dates": date_strs,
        "stock_ids": [s["stock_id"] for s in STOCK_SPECS],
        "stock_groups": {s["stock_id"]: s["precise_group"] for s in STOCK_SPECS},
        "special_dates": special_dates,
    }


def create_market_fixture_db(
    tmp_dir: str | Path,
    *,
    start_date: str = "2020-01-02",
    end_date: str = "2026-06-30",
    as_of_cutoff: str | None = None,
    include_adjusted: bool = True,
    include_anomalies: bool = True,
    include_future_after: str | None = None,
    leave_active_wal: bool = False,
    inst_days: int = 65,
    chip_days: int = 55,
    seed: int = 20261227,
    filename: str = "market_fixture.db",
) -> SyntheticMarketFixture:
    """Create (or fast-clone from process cache) a multi-year Taiwan market fixture DB."""
    if as_of_cutoff is not None and include_future_after is not None and as_of_cutoff != include_future_after:
        raise ValueError(
            f"Conflicting cutoff dates: as_of_cutoff={as_of_cutoff!r} != include_future_after={include_future_after!r}"
        )
    effective_end = as_of_cutoff or include_future_after or end_date
    cache_key = (
        start_date,
        effective_end,
        include_adjusted,
        include_anomalies,
        inst_days,
        chip_days,
        seed,
    )
    global _PROTOTYPE_CACHE_DIR
    if cache_key not in _PROTOTYPE_CACHE:
        if _PROTOTYPE_CACHE_DIR is None:
            _PROTOTYPE_CACHE_DIR = Path(tempfile.mkdtemp(prefix="twn_e2e_proto_"))
        proto_path = _PROTOTYPE_CACHE_DIR / f"proto_{len(_PROTOTYPE_CACHE)}.db"
        meta = _populate_full_market_db(
            proto_path,
            start_date=start_date,
            end_date=effective_end,
            include_adjusted=include_adjusted,
            include_anomalies=include_anomalies,
            inst_days=inst_days,
            chip_days=chip_days,
            seed=seed,
        )
        finalize_sqlite_file(proto_path, leave_active_wal=False)
        _PROTOTYPE_CACHE[cache_key] = (proto_path, meta)

    proto_path, meta = _PROTOTYPE_CACHE[cache_key]
    dest_dir = Path(tmp_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    db_path = dest_dir / filename
    for suffix in ("-wal", "-shm"):
        stale_sidecar = Path(f"{db_path}{suffix}")
        if stale_sidecar.exists():
            stale_sidecar.unlink()
    shutil.copy2(proto_path, db_path)

    if include_future_after:
        append_future_market_rows(db_path, extra_days=30, seed=777)

    finalize_sqlite_file(db_path, leave_active_wal=leave_active_wal)

    return SyntheticMarketFixture(
        db_path=db_path,
        as_of=meta["as_of"],
        trading_dates=list(meta["trading_dates"]),
        stock_ids=list(meta["stock_ids"]),
        stock_groups=dict(meta["stock_groups"]),
        special_dates=json.loads(json.dumps(meta["special_dates"])),
    )


# ---------------------------------------------------------------------------
# Focused PIT Boundary & Backtest Execution Fixture DB
# ---------------------------------------------------------------------------

def create_pit_boundary_db(
    tmp_dir: str | Path,
    *,
    as_of: str = "2026-05-14",
    filename: str = "pit_boundary.db",
) -> dict[str, Any]:
    """Build a crisp, fast PIT boundary fixture straddling all 6 look-ahead traps.

    Covers:
    - Monthly revenue 9th vs 10th of M+1 statutory filing boundary
    - All 4 quarterly EPS filing dates (Q1 May 15, Q2 Aug 14, Q3 Nov 14, Q4 Mar 31)
    - Friday TDCC snapshot release boundary (Friday 2026-05-15 vs prior Friday 2026-05-08)
    - Stale vs fresh daily_chip / institutional_daily / KD recency boundary
    - Poisoned branch_point_nature & valuation_snapshot caches
    - Future monthly_pe, stock_capital_snapshot, etf_holdings, and kline_technical rows
    - high_risk missing-retail stock (only 2 of 3 available passing -> must not fire)
    - Deterministic strong_buy (8358) & limit-up strong_buy (1901) + pattern_rank_history
      for exact closed-form cost & avoidance backtest verification.
    """
    dest_dir = Path(tmp_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    db_path = dest_dir / filename
    initialize_three_layer_schema(db_path, include_adjusted=True)

    as_of_dt = date.fromisoformat(as_of)
    # Cover 2024-01-02 through at least 2026-05-29 (and >= 15 business days past any later custom as_of)
    default_end = date(2026, 5, 29)
    if as_of_dt <= date(2026, 5, 15):
        end_dt = default_end
    else:
        end_dt = pd.bdate_range(start=as_of_dt, periods=16)[-1].date()
    dates = pd.bdate_range(start="2024-01-02", end=end_dt.isoformat())
    date_strs = [ts.strftime("%Y-%m-%d") for ts in dates]
    as_of_idx = next(i for i, ds in enumerate(date_strs) if ds >= as_of)
    as_of_actual = date_strs[as_of_idx]

    # Pick deterministic Friday & Monday around as_of
    friday_date = "2026-05-15"
    prior_friday = "2026-05-08"
    earlier_friday = "2026-05-01"
    monday_date = "2026-05-18"

    # Deterministic backtest signal date (18 trading days before as_of)
    bt_sig_idx = max(90, as_of_idx - 18)
    bt_sig_date = date_strs[bt_sig_idx]
    bt_entry_date = date_strs[bt_sig_idx + 1]
    bt_exit_date = date_strs[bt_sig_idx + 5]
    bt_exit_date_plus1 = date_strs[bt_sig_idx + 6]

    pit_stocks = [
        ("8358", "金居", "電子零組件業", "AI伺服器"),
        ("2330", "台積電", "半導體業", "AI伺服器"),
        ("2382", "廣達", "電腦及週邊設備業", "AI伺服器"),
        ("3231", "緯創", "電腦及週邊設備業", "AI伺服器"),
        ("6669", "緯穎", "電腦及週邊設備業", "AI伺服器"),
        ("2317", "鴻海", "其他電子業", "AI伺服器"),
        ("2357", "華碩", "電腦及週邊設備業", "AI伺服器"),
        ("3711", "日月光投控", "半導體業", "AI伺服器"),
        ("2603", "長榮", "航運業", "航運高殖利率"),
        ("2615", "萬海", "航運業", "航運高殖利率"),
        ("1901", "測試漲停", "電子零組件業", "金融與異常測試"),
        ("1904", "測試零量", "電子零組件業", "金融與異常測試"),
    ]

    rng = np.random.default_rng(20260514)
    kline_rows: list[tuple[Any, ...]] = []
    closes_map: dict[str, np.ndarray] = {}
    for s_idx, (sid, _nm, _ind, _grp) in enumerate(pit_stocks):
        n = len(dates)
        base = 90.0 + s_idx * 10.0
        rets = rng.normal(0.0005, 0.006, size=n)
        closes = base * np.cumprod(1.0 + rets)
        opens = closes * (1.0 + rng.normal(0.0, 0.002, size=n))
        highs = np.maximum(opens, closes) * 1.007
        lows = np.minimum(opens, closes) * 0.993
        vols = np.full(n, 2200, dtype=np.int64)

        # Crisp breakout & rising volume on boundary dates (May 8, May 11, as_of, May 15) for AI伺服器 peers
        if _grp == "AI伺服器":
            breakout_indices = sorted(
                {as_of_idx}
                | {
                    date_strs.index(b_date)
                    for b_date in ("2026-05-08", "2026-05-11", "2026-05-15")
                    if b_date in date_strs
                }
            )
            for bi in breakout_indices:
                p_hi = float(np.max(highs[max(0, bi - 105) : max(1, bi - 4)]))
                ct = max(closes[bi - 1] * 1.025, p_hi * 1.008)
                opens[bi] = closes[bi - 1] * 1.005
                closes[bi] = ct
                highs[bi] = ct * 1.006
                lows[bi] = opens[bi] * 0.996
                vols[bi] = 3600 if bi <= as_of_idx else 3750

        # Exact deterministic prices around bt_sig_idx for test_f1_07
        if sid == "8358":
            scale_pre = 100.0 / max(closes[bt_sig_idx], 1e-6)
            opens[: bt_sig_idx + 1] *= scale_pre
            highs[: bt_sig_idx + 1] *= scale_pre
            lows[: bt_sig_idx + 1] *= scale_pre
            closes[: bt_sig_idx + 1] *= scale_pre
            closes[bt_sig_idx] = 100.0
            opens[bt_sig_idx] = 98.5
            highs[bt_sig_idx] = 100.8
            lows[bt_sig_idx] = 98.0
            vols[bt_sig_idx] = 3200
            opens[bt_sig_idx + 1] = 102.0
            highs[bt_sig_idx + 1] = 104.0
            lows[bt_sig_idx + 1] = 101.0
            closes[bt_sig_idx + 1] = 103.5
            for k in range(2, 5):
                opens[bt_sig_idx + k] = 104.0 + k
                closes[bt_sig_idx + k] = 105.0 + k
                highs[bt_sig_idx + k] = 106.0 + k
                lows[bt_sig_idx + k] = 103.5 + k
            # Set BOTH t+5 and t+6 close == 112.2 for unambiguous hold_days=5 exit price
            for k in (5, 6):
                opens[bt_sig_idx + k] = 111.5
                closes[bt_sig_idx + k] = 112.2
                highs[bt_sig_idx + k] = 113.0
                lows[bt_sig_idx + k] = 111.0
            if bt_sig_idx + 7 < n:
                scale_post = 113.0 / max(closes[bt_sig_idx + 7], 1e-6)
                opens[bt_sig_idx + 7 :] *= scale_post
                highs[bt_sig_idx + 7 :] *= scale_post
                lows[bt_sig_idx + 7 :] *= scale_post
                closes[bt_sig_idx + 7 :] *= scale_post
        elif sid == "1901":
            # strong_buy on bt_sig_idx, followed by LIMIT-UP LOCKED open on bt_sig_idx + 1
            # Re-anchor surrounding closes smoothly so 1901 is purely a limit-up test without jump artifacts
            scale_pre = 100.0 / max(closes[bt_sig_idx], 1e-6)
            opens[: bt_sig_idx + 1] *= scale_pre
            highs[: bt_sig_idx + 1] *= scale_pre
            lows[: bt_sig_idx + 1] *= scale_pre
            closes[: bt_sig_idx + 1] *= scale_pre
            closes[bt_sig_idx] = 100.0
            opens[bt_sig_idx] = 99.0
            highs[bt_sig_idx] = 100.5
            lows[bt_sig_idx] = 98.5
            vols[bt_sig_idx] = 3000
            opens[bt_sig_idx + 1] = 110.0
            highs[bt_sig_idx + 1] = 110.0
            lows[bt_sig_idx + 1] = 110.0
            closes[bt_sig_idx + 1] = 110.0
            vols[bt_sig_idx + 1] = 1200
            if bt_sig_idx + 2 < n:
                scale_post = 111.0 / max(closes[bt_sig_idx + 2], 1e-6)
                opens[bt_sig_idx + 2 :] *= scale_post
                highs[bt_sig_idx + 2 :] *= scale_post
                lows[bt_sig_idx + 2 :] *= scale_post
                closes[bt_sig_idx + 2 :] *= scale_post
        elif sid == "2603":
            # Deterministic bearish pattern drop from open[t+1]=100.0 to close[t+5]=92.0 (+8.0% avoidance)
            scale_pre = 101.0 / max(closes[bt_sig_idx], 1e-6)
            opens[: bt_sig_idx + 1] *= scale_pre
            highs[: bt_sig_idx + 1] *= scale_pre
            lows[: bt_sig_idx + 1] *= scale_pre
            closes[: bt_sig_idx + 1] *= scale_pre
            closes[bt_sig_idx] = 101.0
            opens[bt_sig_idx + 1] = 100.0
            highs[bt_sig_idx + 1] = 100.5
            lows[bt_sig_idx + 1] = 98.0
            closes[bt_sig_idx + 1] = 98.5
            for k in range(2, 5):
                opens[bt_sig_idx + k] = 98.0 - k
                closes[bt_sig_idx + k] = 97.0 - k
                highs[bt_sig_idx + k] = 98.5 - k
                lows[bt_sig_idx + k] = 96.5 - k
            for k in (5, 6):
                opens[bt_sig_idx + k] = 93.0
                closes[bt_sig_idx + k] = 92.0
                highs[bt_sig_idx + k] = 93.5
                lows[bt_sig_idx + k] = 91.5
            if bt_sig_idx + 7 < n:
                scale_post = 91.5 / max(closes[bt_sig_idx + 7], 1e-6)
                opens[bt_sig_idx + 7 :] *= scale_post
                highs[bt_sig_idx + 7 :] *= scale_post
                lows[bt_sig_idx + 7 :] *= scale_post
                closes[bt_sig_idx + 7 :] *= scale_post
        elif sid == "2615":
            # 5-bar rise >= +14% ending on as_of (for high_risk missing-retail test)
            for k in range(5):
                idx = as_of_idx - 4 + k
                c_step = closes[idx - 1] * 1.030
                opens[idx] = closes[idx - 1] * 1.005
                closes[idx] = c_step
                highs[idx] = c_step * 1.005
                lows[idx] = opens[idx] * 0.996

        ind = _compute_trailing_indicators(highs, lows, closes)

        # Exact KD golden cross on bt_sig_idx for 8358 & 1901 (strong_buy backtest)
        if sid in ("8358", "1901"):
            ind["kd_k"][bt_sig_idx - 1] = 40.0
            ind["kd_d"][bt_sig_idx - 1] = 45.0
            ind["kd_k"][bt_sig_idx] = 55.0
            ind["kd_d"][bt_sig_idx] = 48.0
        if sid == "8358":
            ind["kd_k"][as_of_idx - 1] = 42.0
            ind["kd_d"][as_of_idx - 1] = 46.0
            ind["kd_k"][as_of_idx] = 56.0
            ind["kd_d"][as_of_idx] = 49.0

        closes_map[sid] = closes
        for i, d_str in enumerate(date_strs):
            # Make 2382 have NULL KD on the last 5 bars up to as_of (stale KD)
            k_v = ind["kd_k"][i]
            d_v = ind["kd_d"][i]
            if sid == "2382" and as_of_idx - 4 <= i <= as_of_idx:
                k_v = float("nan")
                d_v = float("nan")
            # Zero-vol / NULL-OHLC placeholders on 1904
            if sid == "1904" and i == as_of_idx:
                kline_rows.append((d_str, sid, None, None, None, None, 0, None, None, None, None, None, None, None))
                continue
            if sid == "1904" and i == as_of_idx - 1:
                kline_rows.append((d_str, sid, 80.0, 81.0, 79.0, 80.0, 0, 50.0, 50.0, 85.0, 80.0, 75.0, 80.0, 0.0))
                continue
            kline_rows.append(
                (
                    d_str,
                    sid,
                    round(float(opens[i]), 2),
                    round(float(highs[i]), 2),
                    round(float(lows[i]), 2),
                    round(float(closes[i]), 2),
                    int(vols[i]),
                    _nan_to_none(k_v),
                    _nan_to_none(d_v),
                    _nan_to_none(ind["boll_upper"][i]),
                    _nan_to_none(ind["boll_mid"][i]),
                    _nan_to_none(ind["boll_lower"][i]),
                    _nan_to_none(ind["ma20"][i]),
                    _nan_to_none(ind["ma20_slope_pct"][i]),
                )
            )

    # Institutional daily (SHARES = lots * 1000); extend through 2026-05-15 for Q1 EPS boundary
    inst_rows: list[tuple[Any, ...]] = []
    recent_end_idx = as_of_idx
    if friday_date in date_strs:
        recent_end_idx = max(recent_end_idx, date_strs.index(friday_date))
    recent_dates = date_strs[max(0, as_of_idx - 40) : recent_end_idx + 1]
    stale_cutoff_date = date_strs[as_of_idx - 5]
    for sid, _nm, _ind, _grp in pit_stocks:
        for j, d_str in enumerate(recent_dates):
            # 2382 is STALE: no institutional_daily rows after as_of - 5 trading days
            if sid == "2382" and d_str > stale_cutoff_date:
                continue
            if sid == "8358" and d_str == as_of_actual:
                # Exact known values: Foreign 2,500,000 - 500,000 = 2,000 lots; Trust 500,000 - 0 = 500 lots -> total 2,500 lots
                # Wait: make Foreign=2,000,000-500,000=1500 lots + Trust=600,000-100,000=500 lots => total exact 2,000.0 lots!
                inst_rows.append((d_str, sid, "Foreign_Investor", 2_000_000, 500_000))
                inst_rows.append((d_str, sid, "Investment_Trust", 600_000, 100_000))
            elif sid in ("8358", "1901") and bt_sig_date >= d_str >= date_strs[bt_sig_idx - 5]:
                inst_rows.append((d_str, sid, "Foreign_Investor", 1_200_000, 200_000))
                inst_rows.append((d_str, sid, "Investment_Trust", 600_000, 100_000))
            elif _grp == "AI伺服器":
                inst_rows.append((d_str, sid, "Foreign_Investor", 900_000, 300_000))
                # Recent 5d trust entry vs prior 7d flat/negative
                if d_str >= date_strs[as_of_idx - 4]:
                    inst_rows.append((d_str, sid, "Investment_Trust", 450_000, 50_000))
                else:
                    inst_rows.append((d_str, sid, "Investment_Trust", 50_000, 90_000))
            elif sid == "2615":
                inst_rows.append((d_str, sid, "Foreign_Investor", 100_000, 700_000))
                inst_rows.append((d_str, sid, "Investment_Trust", 50_000, 350_000))
            else:
                inst_rows.append((d_str, sid, "Foreign_Investor", 300_000, 250_000))
                inst_rows.append((d_str, sid, "Investment_Trust", 150_000, 120_000))

    # Daily chip (BOARD LOTS)
    chip_rows: list[tuple[Any, ...]] = []
    for sid, _nm, _ind, _grp in pit_stocks:
        for d_str in recent_dates:
            if sid == "2382" and d_str > stale_cutoff_date:
                continue
            px = round(float(closes_map[sid][date_strs.index(d_str)]), 2)
            if sid == "8358" and d_str == as_of_actual:
                # Exact net = 400 - 50 = 350 lots (top branch 400, seller -50) -> main_1 == 350.0 lots
                chip_rows.append((d_str, sid, "9200", "凱基台北主力", px, 400, 0))
                chip_rows.append((d_str, sid, "9600", "群益散戶", px, 0, 50))
            elif sid in ("8358", "1901") and d_str == bt_sig_date:
                # Guarantees f1 (>=20% single branch) and f2 (top10_buy > 1.5*abs(top10_sell))
                chip_rows.append((d_str, sid, "9200", "凱基台北主力", px, 700, 0))
                chip_rows.append((d_str, sid, "9201", "元大總公司", px, 300, 0))
                chip_rows.append((d_str, sid, "9600", "群益散戶", px, 0, 200))
            elif sid == "8358":
                # Consistent accumulation by 9200 across 35+ days (no overnight flips!)
                chip_rows.append((d_str, sid, "9200", "凱基台北主力", px, 320, 0))
                chip_rows.append((d_str, sid, "9201", "元大總公司", px, 120, 10))
                chip_rows.append((d_str, sid, "9600", "群益散戶", px, 10, 120))
            elif sid == "2615":
                chip_rows.append((d_str, sid, "9200", "凱基台北主力", px, 20, 420))
                chip_rows.append((d_str, sid, "9600", "群益散戶", px, 80, 10))
            else:
                chip_rows.append((d_str, sid, "9201", "元大總公司", px, 180, 70))
                chip_rows.append((d_str, sid, "9600", "群益散戶", px, 40, 90))

    # POISONED branch_point_nature (labels accumulating '9200' as 'next_day'!)
    poisoned_nature_rows = [
        ("9200", "凱基台北主力", "next_day", 0.15, 1.0, "POISONED_CACHE"),
        ("9201", "元大總公司", "next_day", 0.20, 1.0, "POISONED_CACHE"),
    ]

    # TDCC custodian_shareholders straddling Friday 2026-05-15 vs prior Fridays
    custodian_rows: list[tuple[Any, ...]] = []
    for sid, _nm, _ind, _grp in pit_stocks:
        if sid == "2615":
            # MISSING levels '1'..'5' (retail unknown!) + level '17' NOT rising (delta < 0)
            # => cond_rise=True, cond_main_sell=True, cond_retail_buy=None, cond_cust_up=False
            # => only 2 of 3 available factors pass; MUST NOT pass required=3!
            custodian_rows.append((earlier_friday, sid, "17", 20000, 100.0, 100_000_000))
            custodian_rows.append((prior_friday, sid, "17", 19500, 100.0, 100_000_000))
            continue
        for f_str, small_p, total_p in (
            (earlier_friday, 16000, 22000),
            (prior_friday, 15200, 21000),
            # Sharp reversal on Friday 2026-05-15 (must be hidden on Friday strict_pit=True, visible Monday!)
            (friday_date, 25000, 35000),
        ):
            for lvl in ("1", "2", "3", "4", "5"):
                custodian_rows.append((f_str, sid, lvl, small_p // 5, 4.5, small_p * 200))
            for lvl in ("15", "16"):
                custodian_rows.append((f_str, sid, lvl, 100, 28.0, 25_000_000))
            custodian_rows.append((f_str, sid, "17", total_p, 100.0, 100_000_000))

    # Monthly revenue straddling May 9/10 & May 14 statutory boundaries
    # Dedicated fresh stock 3231 carries the May 9 vs May 10 monthly revenue transition
    # (decoupled from stale-flow stock 2382 which has no institutional/chip rows after as_of - 5d).
    rev_rows: list[tuple[Any, ...]] = []
    for sid, _nm, _ind, _grp in pit_stocks:
        # Clean 12 months history up to 2026-03
        for yr, mo in (
            (2025, 4), (2025, 5), (2025, 6), (2025, 7), (2025, 8), (2025, 9),
            (2025, 10), (2025, 11), (2025, 12), (2026, 1), (2026, 2), (2026, 3),
        ):
            yoy = -4.0 if sid == "3231" and (yr, mo) == (2026, 3) else 18.0
            rev_rows.append((f"{yr}-{mo:02d}-01", sid, 1_500_000.0, yr, mo, yoy, as_of_actual))

        if sid == "8358":
            # Filed Apr 2026 (available May 10 <= May 14): POSITIVE +25%
            rev_rows.append(("2026-04-01", sid, 1_850_000.0, 2026, 4, 25.0, as_of_actual))
            # Unfiled May 2026 (available Jun 10 > May 14): TRAP NEGATIVE -80%
            rev_rows.append(("2026-05-01", sid, 400_000.0, 2026, 5, -80.0, as_of_actual))
        elif sid == "2330":
            # Filed Apr 2026 POSITIVE, while EPS carries the May 14 vs May 15 Q1 filing transition
            rev_rows.append(("2026-04-01", sid, 2_200_000.0, 2026, 4, 22.0, as_of_actual))
        elif sid == "3231":
            # Dedicated May 9 vs May 10 monthly revenue boundary:
            # 2026-03 YoY=-4.0% (excluded on May 8); 2026-04 YoY=+30.0% available May 10 (included on May 11+)
            rev_rows.append(("2026-04-01", sid, 1_900_000.0, 2026, 4, 30.0, as_of_actual))
            # Unfiled May 2026 (available Jun 10): TRAP NEGATIVE -50%
            rev_rows.append(("2026-05-01", sid, 800_000.0, 2026, 5, -50.0, as_of_actual))
        else:
            rev_rows.append(("2026-04-01", sid, 1_600_000.0, 2026, 4, 15.0, as_of_actual))

    # Quarterly EPS straddling all 4 statutory deadlines (Q1 May 15, Q2 Aug 14, Q3 Nov 14, Q4 Mar 31)
    eps_rows: list[tuple[Any, ...]] = []
    for sid, _nm, _ind, _grp in pit_stocks:
        # 2025 Q1..Q4
        eps_rows.append(("2025-03-31", sid, 2.1, 2.0, "mops", 2025, 1, as_of_actual))
        eps_rows.append(("2025-06-30", sid, 2.3, 2.2, "mops", 2025, 2, as_of_actual))
        eps_rows.append(("2025-09-30", sid, 2.5, 2.4, "mops", 2025, 3, as_of_actual))
        if sid == "2330":
            # 2025Q4 (filed Mar 31, available on May 14) is NEGATIVE (-0.5)
            eps_rows.append(("2025-12-31", sid, -0.5, -0.5, "mops", 2025, 4, as_of_actual))
            # 2026Q1 (quarter-end Mar 31, statutory available May 15 > May 14) is POSITIVE (+4.2) -> LOOK-AHEAD TRAP!
            eps_rows.append(("2026-03-31", sid, 4.2, 4.1, "mops", 2026, 1, as_of_actual))
        else:
            eps_rows.append(("2025-12-31", sid, 3.2, 3.1, "mops", 2025, 4, as_of_actual))
            eps_rows.append(("2026-03-31", sid, 3.6, 3.5, "mops", 2026, 1, as_of_actual))

    # Monthly PE: 26 non-constant months including ym == '2026-05' (same month) & '2026-06' (future extreme trap)
    pe_rows: list[tuple[Any, ...]] = []
    pe_months = pd.date_range(start="2024-03-01", end="2026-06-01", freq="MS")
    for s_idx, (sid, _nm, _ind, _grp) in enumerate(pit_stocks):
        for m_idx, mts in enumerate(pe_months):
            ym = mts.strftime("%Y-%m")
            if ym >= "2026-05":
                pe_val = 180.0  # Extreme current/future month trap
            else:
                pe_val = 11.0 + ((m_idx * 5 + s_idx * 2) % 12)
            pe_rows.append((ym, sid, 100.0 + m_idx, round(100.0 / pe_val, 3), float(pe_val), as_of_actual))

    # Stock capital snapshot: historical + future trap
    cap_rows = []
    for sid, _nm, _ind, _grp in pit_stocks:
        cap_rows.append(("2025-12-31", sid, 1_000_000_000.0, 1_000_000_000.0, "mops", "https://mops.twse.com.tw", as_of_actual))
        cap_rows.append(("2026-05-25", sid, 50_000_000.0, 50_000_000.0, "mops_future", "https://mops.twse.com.tw", "2026-05-25"))

    # POISONED valuation_snapshot (tier='瘋狂' for 8358)
    val_rows = []
    for sid, _nm, _ind, _grp in pit_stocks:
        val_rows.append(
            (
                sid, "2026-05-29", 1.0, "poisoned", 0.8, 1.2, "low", 1, 1.0, 1.0,
                10.0, 12.0, 14.0, 16.0, 18.0, 10.0, 12.0, 14.0, 16.0, 18.0,
                120.0, "瘋狂", "peak", "D", 99.0, 24, "ok", "2026-05-29",
                "pe_band", "pe", "2026", "own_history",
                json.dumps([10.0, 12.0, 14.0, 16.0, 18.0, 20.0]),
                json.dumps([10.0, 12.0, 14.0, 16.0, 18.0, 20.0]),
                8, "poisoned",
            )
        )

    # ETF basic + holdings on hist-2, hist (as_of), and hist+5 (future huge inflow trap)
    etf_basic_rows = [
        ("00999A", "主動台灣AI成長", "主動台灣AI成長ETF", "統一投信", "equity", 1, 1, "2024-05-01", 500_000_000.0, as_of_actual),
        ("0050", "元大台灣50", "元大台灣卓越50ETF", "元大投信", "equity", 0, 1, "2003-06-30", 800_000_000.0, as_of_actual),
    ]
    etf_prev_date = date_strs[as_of_idx - 2]
    etf_future_date = date_strs[min(len(date_strs) - 1, as_of_idx + 5)]
    etf_holdings_rows = [
        (etf_prev_date, "00999A", "8358", "金居", 6.0, 5_000_000.0, etf_prev_date),
        (etf_prev_date, "00999A", "2330", "台積電", 8.0, 7_000_000.0, etf_prev_date),
        (as_of_actual, "00999A", "8358", "金居", 6.5, 5_400_000.0, as_of_actual),
        (as_of_actual, "00999A", "2330", "台積電", 7.8, 6_800_000.0, as_of_actual),
        # Future huge inflow trap on 2603 (must NEVER appear when as_of=2026-05-14!)
        (etf_future_date, "00999A", "8358", "金居", 2.0, 1_000_000.0, etf_future_date),
        (etf_future_date, "00999A", "2603", "長榮", 25.0, 50_000_000.0, etf_future_date),
    ]

    # Pattern rank history rows for test_f1_07 (bullish 8358 + bearish 2603)
    pattern_hist_rows = [
        (
            bt_sig_date, "D", "bullish", "bullish_engulfing", 1, "8358", "金居",
            0.85, 0.85, bt_sig_date, 100.0, 3200.0, 102.0, 115.0, 96.0, 1.8, 1, "rule", "{}", bt_sig_date,
        ),
        (
            bt_sig_date, "D", "bearish", "bearish_engulfing", 1, "2603", "長榮",
            0.82, 0.82, bt_sig_date, 101.0, 2200.0, 100.0, 90.0, 106.0, 1.7, 1, "rule", "{}", bt_sig_date,
        ),
    ]

    conn = sqlite3.connect(str(db_path))
    try:
        conn.executemany(
            "INSERT OR REPLACE INTO stock_basic (stock_id, name, industry, list_date, type, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [(sid, nm, ind, "2010-01-04", "twse", as_of_actual) for sid, nm, ind, _grp in pit_stocks],
        )
        conn.executemany(
            "INSERT OR REPLACE INTO stock_theme_cache (stock_id, name, industry, precise_group, hot_tags, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [
                (sid, nm, ind, grp, json.dumps([grp], ensure_ascii=False), as_of_actual)
                for sid, nm, ind, grp in pit_stocks
            ],
        )
        conn.executemany(
            "INSERT OR REPLACE INTO kline_technical "
            "(date, stock_id, open, high, low, close, volume, kd_k, kd_d, boll_upper, boll_mid, boll_lower, ma20, ma20_slope_pct) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            kline_rows,
        )
        conn.executemany(
            "INSERT OR REPLACE INTO institutional_daily (date, stock_id, name, buy, sell) VALUES (?, ?, ?, ?, ?)",
            inst_rows,
        )
        conn.executemany(
            "INSERT OR REPLACE INTO daily_chip (date, stock_id, securities_trader_id, securities_trader, price, buy, sell) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            chip_rows,
        )
        conn.executemany(
            "INSERT OR REPLACE INTO branch_point_nature "
            "(securities_trader_id, securities_trader, nature, win_rate, avg_hold_days, note) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            poisoned_nature_rows,
        )
        conn.executemany(
            "INSERT OR REPLACE INTO custodian_shareholders "
            "(date, stock_id, holding_shares_level, people, percent, unit) VALUES (?, ?, ?, ?, ?, ?)",
            custodian_rows,
        )
        conn.executemany(
            "INSERT OR REPLACE INTO monthly_revenue "
            "(date, stock_id, revenue, revenue_year, revenue_month, yoy_pct, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            rev_rows,
        )
        conn.executemany(
            "INSERT OR REPLACE INTO quarterly_eps "
            "(date, stock_id, eps_basic, eps_diluted, source, year, quarter, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            eps_rows,
        )
        conn.executemany(
            "INSERT OR REPLACE INTO monthly_pe (ym, stock_id, close_avg, ttm_eps, pe, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            pe_rows,
        )
        conn.executemany(
            "INSERT OR REPLACE INTO stock_capital_snapshot "
            "(date, stock_id, issued_common_shares, diluted_shares, source_name, source_url, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            cap_rows,
        )
        conn.executemany(
            "INSERT OR REPLACE INTO valuation_snapshot "
            "(stock_id, as_of, forecast_eps, forecast_method, forecast_low_eps, forecast_high_eps, "
            "forecast_confidence, forecast_signal_count, ttm_eps, annual_eps_est, "
            "pe_q1, pe_q2, pe_q3, pe_q4, pe_q5, price_b1, price_b2, price_b3, price_b4, price_b5, "
            "current_close, tier, cycle_tier, eps_grade, pe_percentile, months_covered, status, updated_at, "
            "valuation_method, band_metric, target_period, band_source, anchor_values_json, price_anchors_json, "
            "peer_count, status_reason) "
            "VALUES (" + ",".join(["?"] * 36) + ")",
            val_rows,
        )
        conn.executemany(
            "INSERT OR REPLACE INTO etf_basic "
            "(etf_id, name, full_name, issuer, fund_type, is_active, is_domestic, listed_date, units_outstanding, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            etf_basic_rows,
        )
        conn.executemany(
            "INSERT OR REPLACE INTO etf_holdings "
            "(date, etf_id, stock_id, stock_name, weight_pct, shares, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            etf_holdings_rows,
        )
        conn.executemany(
            "INSERT OR REPLACE INTO pattern_rank_history "
            "(as_of, timeframe, direction, pattern_id, rank_no, stock_id, name, confidence, score, "
            "last_anchor_date, close_price, volume, entry_price, target_price, stop_loss, "
            "volume_ratio, volume_confirmed, source, pattern_json, computed_at) "
            "VALUES (" + ",".join(["?"] * 20) + ")",
            pattern_hist_rows,
        )
        conn.commit()
    finally:
        conn.close()

    finalize_sqlite_file(db_path, leave_active_wal=False)
    return {
        "db_path": db_path,
        "as_of": as_of_actual,
        "friday_date": friday_date,
        "prior_friday": prior_friday,
        "monday_date": monday_date,
        "etf_future_date": etf_future_date,
        "bt_sig_date": bt_sig_date,
        "bt_entry_date": bt_entry_date,
        "bt_exit_date": bt_exit_date,
        "bt_exit_date_plus1": bt_exit_date_plus1,
        "group_map": {sid: grp for sid, _nm, _ind, grp in pit_stocks},
    }


# ---------------------------------------------------------------------------
# Pure-Noise Market DB (Anti-Overfitting & High-FDR Control)
# ---------------------------------------------------------------------------

def create_noise_market_db(
    tmp_dir: str | Path,
    *,
    seed: int = 99999,
    start_date: str = "2021-01-04",
    end_date: str = "2026-06-30",
    filename: str = "noise_market.db",
) -> Path:
    """Create a zero-drift independent Gaussian random-walk market DB (12 stocks x 5.5y)."""
    dest_dir = Path(tmp_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    db_path = dest_dir / filename
    initialize_three_layer_schema(db_path, include_adjusted=True)

    rng = np.random.default_rng(seed)
    dates = pd.bdate_range(start=start_date, end=end_date)
    date_strs = [ts.strftime("%Y-%m-%d") for ts in dates]
    as_of_str = date_strs[-1]

    noise_stocks = [(f"{5001 + i:04d}", f"隨機股{i+1}", "其他業", "隨機對照") for i in range(12)]
    kline_rows: list[tuple[Any, ...]] = []
    adj_rows: list[tuple[Any, ...]] = []
    for sid, _nm, _ind, _grp in noise_stocks:
        n = len(dates)
        # Zero-drift pure i.i.d. log-returns (sigma=1.5%/day)
        log_rets = rng.normal(0.0, 0.015, size=n)
        closes = 100.0 * np.exp(np.cumsum(log_rets))
        opens = np.roll(closes, 1) * np.exp(rng.normal(0.0, 0.003, size=n))
        opens[0] = 100.0
        highs = np.maximum(opens, closes) * (1.0 + np.abs(rng.normal(0.005, 0.003, size=n)))
        lows = np.minimum(opens, closes) * (1.0 - np.abs(rng.normal(0.005, 0.003, size=n)))
        vols = rng.integers(1200, 3500, size=n)
        ind = _compute_trailing_indicators(highs, lows, closes)
        for i, d_str in enumerate(date_strs):
            kline_rows.append(
                (
                    d_str, sid,
                    round(float(opens[i]), 2), round(float(highs[i]), 2),
                    round(float(lows[i]), 2), round(float(closes[i]), 2),
                    int(vols[i]),
                    _nan_to_none(ind["kd_k"][i]), _nan_to_none(ind["kd_d"][i]),
                    _nan_to_none(ind["boll_upper"][i]), _nan_to_none(ind["boll_mid"][i]),
                    _nan_to_none(ind["boll_lower"][i]), _nan_to_none(ind["ma20"][i]),
                    _nan_to_none(ind["ma20_slope_pct"][i]),
                )
            )
            adj_rows.append((sid, d_str, round(float(closes[i]), 4), 0.0, 1.0))

    conn = sqlite3.connect(str(db_path))
    try:
        conn.executemany(
            "INSERT OR REPLACE INTO stock_basic (stock_id, name, industry, list_date, type, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [(sid, nm, ind, "2010-01-04", "twse", as_of_str) for sid, nm, ind, _grp in noise_stocks],
        )
        conn.executemany(
            "INSERT OR REPLACE INTO stock_theme_cache (stock_id, name, industry, precise_group, hot_tags, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [(sid, nm, ind, grp, '["隨機對照"]', as_of_str) for sid, nm, ind, grp in noise_stocks],
        )
        conn.executemany(
            "INSERT OR REPLACE INTO kline_technical "
            "(date, stock_id, open, high, low, close, volume, kd_k, kd_d, boll_upper, boll_mid, boll_lower, ma20, ma20_slope_pct) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            kline_rows,
        )
        conn.executemany(
            "INSERT OR REPLACE INTO kline_adjusted_research (stock_id, date, adj_close, dividend, split_ratio) "
            "VALUES (?, ?, ?, ?, ?)",
            adj_rows,
        )
        conn.commit()
    finally:
        conn.close()

    finalize_sqlite_file(db_path, leave_active_wal=False)
    return db_path


# ---------------------------------------------------------------------------
# Future-Row Appender (Opaque-Box Before-vs-After PIT Invariance)
# ---------------------------------------------------------------------------

def append_future_market_rows(
    db_path: str | Path,
    *,
    extra_days: int = 30,
    seed: int = 777,
    extreme_reversals: bool = True,
) -> list[str]:
    """Deterministically append strictly future rows across temporal tables after MAX(date).

    Used to prove opaque-box PIT invariance: any query pinned to an earlier as_of MUST
    return byte-identical decisions/metrics before and after calling this function.
    """
    p = Path(db_path)
    rng = np.random.default_rng(seed)
    conn = sqlite3.connect(str(p))
    try:
        max_date_row = conn.execute("SELECT MAX(date) FROM kline_technical").fetchone()
        if not max_date_row or not max_date_row[0]:
            raise ValueError(f"No existing kline_technical rows in {p}")
        last_dt = date.fromisoformat(str(max_date_row[0])[:10])
        future_dates = pd.bdate_range(start=last_dt + timedelta(days=1), periods=extra_days)
        future_strs = [ts.strftime("%Y-%m-%d") for ts in future_dates]

        latest_bars = conn.execute(
            """
            SELECT k.stock_id, k.close, k.volume
            FROM kline_technical k
            JOIN (
                SELECT stock_id, MAX(date) AS md
                FROM kline_technical
                WHERE close IS NOT NULL AND close > 0
                GROUP BY stock_id
            ) m ON m.stock_id = k.stock_id AND m.md = k.date
            """
        ).fetchall()

        has_adj = (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='kline_adjusted_research'"
            ).fetchone()
            is not None
        )

        new_klines: list[tuple[Any, ...]] = []
        new_adj: list[tuple[Any, ...]] = []
        new_inst: list[tuple[Any, ...]] = []
        new_chip: list[tuple[Any, ...]] = []

        for sid, last_close, last_vol in latest_bars:
            px = float(last_close)
            vol_base = max(1500, int(last_vol or 2000))
            for idx, d_str in enumerate(future_strs):
                # Extreme swings intentionally designed to betray any future look-ahead leak
                if extreme_reversals:
                    step = -0.055 if idx % 2 == 0 else 0.065
                else:
                    step = float(rng.normal(0.0, 0.015))
                o = px * (1.0 + step * 0.3)
                px = max(15.0, px * (1.0 + step))
                hi = max(o, px) * 1.01
                lo = min(o, px) * 0.99
                vol = int(vol_base * 1.4)
                new_klines.append(
                    (
                        d_str, str(sid), round(o, 2), round(hi, 2), round(lo, 2), round(px, 2),
                        vol, 85.0, 75.0, round(px * 1.05, 2), round(px, 2), round(px * 0.95, 2),
                        round(px, 2), 0.5,
                    )
                )
                if has_adj:
                    new_adj.append((str(sid), d_str, round(px, 4), 0.0, 1.0))
                new_inst.append((d_str, str(sid), "Foreign_Investor", 50_000, 3_500_000))
                new_inst.append((d_str, str(sid), "Investment_Trust", 10_000, 2_500_000))
                new_chip.append((d_str, str(sid), "9200", "凱基台北主力", round(px, 2), 5, 1800))

        conn.executemany(
            "INSERT OR REPLACE INTO kline_technical "
            "(date, stock_id, open, high, low, close, volume, kd_k, kd_d, boll_upper, boll_mid, boll_lower, ma20, ma20_slope_pct) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            new_klines,
        )
        if has_adj and new_adj:
            conn.executemany(
                "INSERT OR REPLACE INTO kline_adjusted_research (stock_id, date, adj_close, dividend, split_ratio) "
                "VALUES (?, ?, ?, ?, ?)",
                new_adj,
            )
        conn.executemany(
            "INSERT OR REPLACE INTO institutional_daily (date, stock_id, name, buy, sell) VALUES (?, ?, ?, ?, ?)",
            new_inst,
        )
        conn.executemany(
            "INSERT OR REPLACE INTO daily_chip (date, stock_id, securities_trader_id, securities_trader, price, buy, sell) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            new_chip,
        )

        # Also append future monthly_revenue, quarterly_eps, monthly_pe, stock_capital_snapshot, custodian, etf_holdings
        # Never overwrite existing historical monthly_revenue or monthly_pe rows when last_future falls in the same month.
        last_future = date.fromisoformat(future_strs[-1])
        max_pe_row = conn.execute("SELECT MAX(ym) FROM monthly_pe").fetchone()
        max_rev_row = conn.execute("SELECT MAX(date) FROM monthly_revenue").fetchone()
        existing_yms = [last_dt.strftime("%Y-%m")]
        if max_pe_row and max_pe_row[0]:
            existing_yms.append(str(max_pe_row[0])[:7])
        if max_rev_row and max_rev_row[0]:
            existing_yms.append(str(max_rev_row[0])[:7])
        max_existing_ym = max(existing_yms)
        cand_ym = last_future.strftime("%Y-%m")
        if cand_ym <= max_existing_ym:
            ey, em = map(int, max_existing_ym.split("-"))
            fut_y, fut_m = (ey + 1, 1) if em == 12 else (ey, em + 1)
        else:
            fut_y, fut_m = last_future.year, last_future.month
        future_ym = f"{fut_y:04d}-{fut_m:02d}"
        future_rev_d = f"{future_ym}-01"
        for sid, _lc, _lv in latest_bars:
            s = str(sid)
            conn.execute(
                "INSERT OR REPLACE INTO monthly_revenue (date, stock_id, revenue, revenue_year, revenue_month, yoy_pct, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (future_rev_d, s, 9_999_999.0, fut_y, fut_m, 250.0, future_strs[-1]),
            )
            conn.execute(
                "INSERT OR REPLACE INTO quarterly_eps (date, stock_id, eps_basic, eps_diluted, source, year, quarter, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (future_strs[-1], s, 99.0, 98.0, "future_trap", last_future.year + 1, 1, future_strs[-1]),
            )
            conn.execute(
                "INSERT OR REPLACE INTO monthly_pe (ym, stock_id, close_avg, ttm_eps, pe, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (future_ym, s, 500.0, 2.5, 195.0, future_strs[-1]),
            )
            conn.execute(
                "INSERT OR REPLACE INTO stock_capital_snapshot "
                "(date, stock_id, issued_common_shares, diluted_shares, source_name, source_url, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (future_strs[-1], s, 10_000_000.0, 10_000_000.0, "future_trap", "https://example.invalid", future_strs[-1]),
            )
            conn.execute(
                "INSERT OR REPLACE INTO custodian_shareholders (date, stock_id, holding_shares_level, people, percent, unit) "
                "VALUES (?, ?, '17', 99999, 100.0, 100000000)",
                (future_strs[-1], s),
            )
        conn.execute(
            "INSERT OR REPLACE INTO etf_holdings (date, etf_id, stock_id, stock_name, weight_pct, shares, updated_at) "
            "VALUES (?, '00999A', '2603', '長榮', 40.0, 90000000.0, ?)",
            (future_strs[-1], future_strs[-1]),
        )
        conn.commit()
    finally:
        conn.close()

    finalize_sqlite_file(p, leave_active_wal=False)
    return future_strs


# ---------------------------------------------------------------------------
# Large-Universe Strategy Lab Payload Factory (stock_count >= 100 Gate Tests)
# ---------------------------------------------------------------------------

def build_synthetic_large_strategy_lab_payload(
    stock_count: int = 200,
    *,
    family_ids: list[str] | tuple[str, ...] | None = None,
    actionable_long_count: int = 2,
    include_quarantined: bool = True,
    unsafe_quarantined: bool = False,
) -> dict[str, Any]:
    """Build a valid full-gate Strategy Lab payload for stock_count >= 100 validation tests."""
    fams = list(family_ids if family_ids is not None else BASELINE_STRATEGY_FAMILIES)
    families_payload = []
    variants_payload = []
    for idx, fid in enumerate(fams):
        direction = "avoid" if fid == "distribution_warning" else "long"
        is_actionable = direction == "long" and idx < actionable_long_count
        families_payload.append(
            {
                "family": fid,
                "direction": direction,
                "status": "ready",
                "metrics": {
                    "sample_count": 60,
                    "avg_return_pct": 0.95 if is_actionable else -0.15,
                    "profit_factor": 1.28 if is_actionable else 0.92,
                    "win_rate_pct": 54.0 if is_actionable else 45.0,
                },
                "evidence_gate": {
                    "actionable": is_actionable,
                    "reason_codes": [] if is_actionable else ["out_of_sample_net_expectancy_not_positive"],
                },
            }
        )
        variants_payload.append(
            {
                "id": f"{fid}_base",
                "family": fid,
                "direction": direction,
                "metrics": {
                    "sample_count": 65,
                    "avg_return_pct": 0.85 if is_actionable else -0.10,
                    "profit_factor": 1.22 if is_actionable else 0.95,
                },
            }
        )

    stock_ids = [f"{2000 + i:04d}" for i in range(stock_count)]
    if stock_count >= 1:
        stock_ids[0] = "8358"
    decisions = []
    for i, sid in enumerate(stock_ids):
        if include_quarantined and i == stock_count - 1:
            decisions.append(
                {
                    "stock_id": sid,
                    "decision": "buy_on_confirmation" if unsafe_quarantined else "wait_for_signal",
                    "is_active_signal": True if unsafe_quarantined else False,
                    "entry": {"range": [100.0, 102.0] if unsafe_quarantined else []},
                    "exit": {
                        "stop": 95.0 if unsafe_quarantined else None,
                        "targets": [110.0] if unsafe_quarantined else [],
                    },
                    "research_quality": {"status": "quarantined"},
                    "market_view": {
                        "stance": "bullish",
                        "score": 12.0,
                        "coverage_ratio": 0.5,
                        "confidence": "high" if unsafe_quarantined else "low",
                        "quality_status": "quarantined",
                        "quality": {"status": "quarantined"},
                    },
                }
            )
        else:
            decisions.append(
                {
                    "stock_id": sid,
                    "decision": "wait_for_signal",
                    "is_active_signal": False,
                    "entry": {"range": []},
                    "exit": {"stop": None, "targets": []},
                    "research_quality": {"status": "ok"},
                    "market_view": {
                        "stance": "bullish" if i % 2 == 0 else "bearish",
                        "score": 24.0 if i % 2 == 0 else -18.0,
                        "coverage_ratio": 0.75,
                        "confidence": "medium",
                        "quality_status": "ok",
                        "quality": {"status": "ok"},
                    },
                }
            )

    return {
        "status": "ready",
        "as_of": "2026-06-30",
        "families": families_payload,
        "variants": variants_payload,
        "stock_decisions": decisions,
        "decision_count": len(decisions),
        "current_count": 3,
        "evidence_policy": {
            "actionable_long_family_count": actionable_long_count,
        },
    }
