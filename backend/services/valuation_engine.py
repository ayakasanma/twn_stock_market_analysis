# backend/services/valuation_engine.py - EPS 預估與六階估值
from __future__ import annotations

from collections import Counter
import json
import math
from datetime import date, datetime, timedelta
from typing import Any

import numpy as np
import pandas as pd
from sqlalchemy import bindparam, text
from sqlalchemy.orm import Session

from backend.services.bulk_write import upsert_many
from backend.services.db_migrations import ensure_valuation_tables
from backend.services.scheduled_refresh import taipei_today
from backend.services.stock_theme import _INDUSTRY_CODE_MAP, normalize_industry
from backend.services.valuation_inputs import (
    approved_catalyst_stock_ids,
    approved_catalysts_map,
    approved_consensus,
    approved_consensus_map,
    catalyst_scenarios,
    convertible_dilution_map,
    latest_capital,
    latest_capital_map,
    latest_daily_market_valuation,
    latest_daily_market_valuation_map,
    sync_curated_valuation_inputs,
)

TIERS = ["特價", "便宜", "合理", "偏高", "昂貴", "瘋狂"]
TIER_RANK = {tier: i for i, tier in enumerate(TIERS)}
EPS_GRADES = [
    (25.0, "S"),
    (17.0, "AA"),
    (13.0, "A"),
    (10.0, "B"),
]
MIN_PE_MONTHS = 20
DEFAULT_FORECAST_METHOD = "ttm"
MIN_PRECISE_PEERS = 8
MIN_INDUSTRY_PEERS = 12
MIN_PB_PRECISE_PEERS = 6
MIN_PB_INDUSTRY_PEERS = 6
MAX_TTM_STALE_QUARTERS = 2
MAX_REV_STALE_MONTHS = 3
SPLIT_JUMP_THRESHOLD = 0.35
LUMPY_INDUSTRY_MARKERS = ("建材營造", "生技醫療")
PB_PREFERRED_INDUSTRIES = frozenset(
    {"金融保險", "建材營造", "航運業", "鋼鐵工業", "水泥工業", "造紙工業", "玻璃陶瓷", "橡膠工業"}
)
CYCLICAL_INDUSTRIES = frozenset(
    {"航運業", "鋼鐵工業", "水泥工業", "塑膠工業", "造紙工業", "玻璃陶瓷", "橡膠工業"}
)
FINANCIAL_GROUP_MARKERS = ("金融保險", "金控", "銀行", "壽險", "產險", "證券")
MODEL_GUIDANCE = {
    "analyst_consensus": {
        "applicability": "大型法人覆蓋股與次年度估值",
        "limitations": "少於3家、來源超過180日或目標年度不同時不作推薦",
    },
    "ttm": {
        "applicability": "獲利與毛利率相對穩定的公司",
        "limitations": "轉折、循環谷底或仍在虧損時容易落後",
    },
    "ytd_annualized": {
        "applicability": "當年度已有財報且季節性相對穩定",
        "limitations": "一次性收益與淡旺季會放大誤差",
    },
    "reported_run_rate": {
        "applicability": "已公告季度且至少兩項獲利加速證據",
        "limitations": "單季一次性收益或淡旺季明顯時需降權",
    },
    "revenue_adjusted": {
        "applicability": "營收領先獲利轉折且已有至少3個月資料",
        "limitations": "毛利率或產品組合劇變時僅供低信心參考",
    },
    "revenue_run_rate": {
        "applicability": "營收與已公告EPS同步加速",
        "limitations": "營收成長未轉成利潤時會高估",
    },
    "cyclical_revenue_run_rate": {
        "applicability": "循環股由谷底回升且營收、EPS同時加速",
        "limitations": "景氣反轉時衰退速度可能快於模型",
    },
    "downward_revenue_run_rate": {
        "applicability": "營收年減幅度擴大且季獲利同步轉弱的下修估值",
        "limitations": "短期庫存調整或一次性訂單遞延時可能過度保守",
    },
    "deteriorating_run_rate": {
        "applicability": "當年度已公告季獲利明顯低於TTM且多項衰退訊號同時觸發",
        "limitations": "淡季或一次性費用造成單季低谷時可能低估全年獲利",
    },
    "cycle_high": {
        "applicability": "循環股景氣上緣壓力測試",
        "limitations": "不是自動推薦基準，不能視為公司財測",
    },
    "peer_ps": {
        "applicability": "EPS非正但營收與股本可用的轉折或成長股",
        "limitations": "未反映毛利率與費用結構差異，不可冒充PE",
    },
    "own_pb": {
        "applicability": "金融、景氣循環或資產密集型產業之淨值估值",
        "limitations": "需搭配 ROE 變化判讀，淨值品質惡化時 P/B 折價可能持續",
    },
    "peer_pb": {
        "applicability": "金融、循環極端高低谷或虧損正淨值股之同業 P/B 估值",
        "limitations": "未逐一調整同業間 ROE 差異，高 ROE 龍頭可合理享有溢價",
    },
}
CYCLICAL_GROUP_MARKERS = (
    "記憶體",
    "DRAM",
    "NAND",
    "Flash",
    "記憶體模組",
    "矽晶圓",
    "被動元件",
    "面板",
    "鋼鐵",
    "航運",
    "貨櫃",
    "散裝",
    "水泥",
    "塑化",
    "造紙",
    "玻璃",
    "橡膠",
)


def _is_equity_valuation_stock_id(sid: Any) -> bool:
    """Only 4-digit common equities belong in corporate valuation (exclude 00xx ETFs and 91xx TDRs)."""
    s = str(sid or "").strip()
    return s.isascii() and s.isdigit() and len(s) == 4 and not s.startswith(("00", "91"))


def _ensure_theme_cache_table(db: Session) -> None:
    db.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS stock_theme_cache (
                stock_id TEXT PRIMARY KEY,
                name TEXT,
                industry TEXT,
                precise_group TEXT,
                hot_tags TEXT,
                updated_at TEXT
            )
            """
        )
    )


def _quarter_available_after(year: int, quarter: int) -> date:
    """財報公布延遲：Q1→5/15, Q2→8/14, Q3→11/14, Q4→隔年3/31。"""
    if quarter == 1:
        return date(year, 5, 15)
    if quarter == 2:
        return date(year, 8, 14)
    if quarter == 3:
        return date(year, 11, 14)
    return date(year + 1, 3, 31)


def _to_date(value: date | datetime | str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value).strip()[:10])


def _monthly_revenue_available_after(year: int, month: int) -> date:
    """台灣月營收法定公告截止日：次月 10 日。"""
    if month == 12:
        return date(year + 1, 1, 10)
    return date(year, month + 1, 10)


_ALLOWED_INTROSPECT_TABLES = frozenset(
    {
        "kline_technical",
        "monthly_revenue",
        "quarterly_eps",
        "monthly_pe",
        "stock_capital_snapshot",
        "stock_theme_cache",
        "stock_basic",
        "forward_eps_estimate",
        "daily_market_valuation",
        "valuation_snapshot",
        "catalyst_scenario",
        "convertible_bond_snapshot",
    }
)


def _table_columns(db: Session, table_name: str) -> set[str]:
    """Read-only column discovery via PRAGMA table_info (safe under query_only=ON)."""
    if table_name not in _ALLOWED_INTROSPECT_TABLES:
        return set()
    try:
        rows = db.execute(text(f"PRAGMA table_info({table_name})")).fetchall()
    except Exception:
        return set()
    return {str(r[1]) for r in rows if r and len(r) > 1 and r[1]}


def _is_pe_implied_source(src: Any) -> bool:
    return str(src or "").strip().lower() == "pe_implied"


def _quarter_index(year: int, quarter: int) -> int:
    return year * 4 + (quarter - 1)


def _is_missing_scalar(val: Any) -> bool:
    """Return True only for absent/NULL/blank/NaN scalars (NOT Inf or invalid tokens)."""
    if val is None or val is pd.NA or val is pd.NaT:
        return True
    if isinstance(val, str):
        return val.strip() == ""
    if isinstance(val, (float, np.floating)):
        return math.isnan(float(val))
    return False


def _resolve_quarter_key(
    q_date: date,
    year_raw: Any,
    quarter_raw: Any,
) -> tuple[int, int] | None:
    if _is_missing_scalar(year_raw):
        y_i: int | None = q_date.year
    else:
        y_i = _safe_int(year_raw)
    if y_i is None or not (1900 <= y_i <= 2200):
        return None

    if _is_missing_scalar(quarter_raw):
        q_i: int | None = (q_date.month - 1) // 3 + 1
    else:
        q_i = _safe_int(quarter_raw)
    if q_i is None or not (1 <= q_i <= 4):
        return None

    return (y_i, q_i)


def _latest_statutory_quarter_index(on_date: date) -> int:
    """Inverse of _quarter_available_after: newest calendar quarter statutorily filed by on_date."""
    y = on_date.year
    if on_date < date(y, 3, 31):
        return _quarter_index(y - 1, 3)
    if on_date < date(y, 5, 15):
        return _quarter_index(y - 1, 4)
    if on_date < date(y, 8, 14):
        return _quarter_index(y, 1)
    if on_date < date(y, 11, 14):
        return _quarter_index(y, 2)
    return _quarter_index(y, 3)


def _contiguous_ttm_eps(
    q_map: dict[int, float],
    on_date: date,
    *,
    max_stale_quarters: int = MAX_TTM_STALE_QUARTERS,
) -> float | None:
    """Require 4 strictly consecutive calendar quarters with bounded reporting staleness."""
    if len(q_map) < 4:
        return None
    latest_idx = max(q_map)
    if latest_idx < _latest_statutory_quarter_index(on_date) - max_stale_quarters:
        return None
    needed = (latest_idx - 3, latest_idx - 2, latest_idx - 1, latest_idx)
    if not all(idx in q_map for idx in needed):
        return None
    vals = [q_map[idx] for idx in needed]
    if not all(math.isfinite(v) for v in vals):
        return None
    total = sum(vals)
    return float(total) if math.isfinite(total) else None


def _latest_statutory_revenue_month_index(on_date: date) -> int:
    """Newest monthly-revenue period statutorily due by on_date (10th of next month)."""
    ym_now = on_date.year * 12 + (on_date.month - 1)
    return ym_now - 1 if on_date.day >= 10 else ym_now - 2


def _resolve_revenue_ym(
    d_obj: date,
    ry_raw: Any,
    rm_raw: Any,
) -> tuple[int, int] | None:
    if _is_missing_scalar(ry_raw):
        y_i: int | None = d_obj.year
    else:
        y_i = _safe_int(ry_raw)
    if y_i is None or not (1900 <= y_i <= 2200):
        return None

    if _is_missing_scalar(rm_raw):
        m_i: int | None = d_obj.month
    else:
        m_i = _safe_int(rm_raw)
    if m_i is None or not (1 <= m_i <= 12):
        return None

    return (y_i, m_i)


def _extract_revenue_signals(
    entries: list[tuple[date, int, int, Any, Any]],
    as_of: date,
    *,
    max_stale_months: int = MAX_REV_STALE_MONTHS,
) -> tuple[float | None, list[float]]:
    """Compute strict 12M contiguous TTM revenue (NT$) and bounded-span 3M YoY list."""
    if not entries:
        return None, []
    dedup_by_ym: dict[int, tuple[date, float | None, float | None]] = {}
    for d_obj, y_int, m_int, rev_raw, yoy_raw in entries:
        if d_obj > as_of:
            continue
        try:
            avail_rev = max(d_obj, _monthly_revenue_available_after(y_int, m_int))
        except (TypeError, ValueError, OverflowError):
            continue
        if avail_rev > as_of:
            continue
        ym_idx = y_int * 12 + (m_int - 1)
        rev_f = _safe_finite_float(rev_raw)
        yoy_f = _safe_finite_float(yoy_raw)
        prev = dedup_by_ym.get(ym_idx)
        if prev is None or d_obj >= prev[0]:
            dedup_by_ym[ym_idx] = (d_obj, rev_f, yoy_f)

    if not dedup_by_ym:
        return None, []

    expected_ym = _latest_statutory_revenue_month_index(as_of)

    # 1. Strict 12M contiguous positive revenue (NT$ thousands -> NT$)
    ttm_rev: float | None = None
    pos_map = {
        ym_idx: rev_f
        for ym_idx, (_, rev_f, _) in dedup_by_ym.items()
        if rev_f is not None and rev_f > 0.0
    }
    if len(pos_map) >= 12:
        latest_pos = max(pos_map)
        if latest_pos >= expected_ym - max_stale_months:
            if all((latest_pos - off) in pos_map for off in range(12)):
                total_ntd = sum(pos_map[latest_pos - off] for off in range(12)) * 1000.0
                if math.isfinite(total_ntd) and total_ntd > 0.0:
                    ttm_rev = float(total_ntd)

    # 2. 3M YoY: filter non-NULL finite yoy_pct BEFORE taking newest 3; require bounded recency & span.
    yoy_items = sorted(
        (
            (ym_idx, yoy_f)
            for ym_idx, (_, _, yoy_f) in dedup_by_ym.items()
            if yoy_f is not None
        ),
        key=lambda item: item[0],
        reverse=True,
    )
    yoys_3m: list[float] = []
    if len(yoy_items) >= 3:
        top3 = yoy_items[:3]
        newest_ym = top3[0][0]
        third_ym = top3[2][0]
        if newest_ym >= expected_ym - max_stale_months and (newest_ym - third_ym) <= 4:
            yoys_3m = [y for _, y in top3]

    return ttm_rev, yoys_3m


_ANCHOR_QUANTILES = (0.05, 0.15, 0.35, 0.65, 0.80, 0.90)


def _quantile_from_sorted(sorted_vals: list[float], q: float) -> float:
    n = len(sorted_vals)
    pos = (n - 1) * q
    lo = int(math.floor(pos))
    hi = min(n - 1, lo + 1)
    frac = pos - lo
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * frac


def _robust_six_anchors_from_sorted(
    sorted_vals: list[float],
    min_samples: int = MIN_PE_MONTHS,
) -> list[float] | None:
    """Order-statistic empirical quantile anchor builder on pre-sorted finite (0, 200) values.

    Emits [p05, p15, p35, p65, p80, p90] so the 5 tier boundaries anchors[1:] = [p15..p90]
    keep 特價 (<=p15), 便宜 (p15..p35), 合理 (p35..p65, centered on median p50),
    偏高 (p65..p80), 昂貴 (p80..p90), and 瘋狂 (>p90) immune to right-skewed trough P/E spikes.
    """
    n = len(sorted_vals)
    if n < min_samples:
        return None
    raw = [_quantile_from_sorted(sorted_vals, q) for q in _ANCHOR_QUANTILES]
    if not all(math.isfinite(v) and v > 0.0 for v in raw):
        return None
    anchors = [round(v, 6) for v in raw]
    if all(anchors[idx] < anchors[idx + 1] for idx in range(5)):
        return anchors
    # Fallback only when tied/quantized values collide at adjacent percentiles:
    # preserve the robust [p05, p90] envelope instead of falling back to extreme tails.
    low = raw[0]
    high = raw[-1]
    if high <= low:
        return None
    step = (high - low) / 5.0
    spaced = [round(low + step * idx, 6) for idx in range(6)]
    return spaced if all(spaced[idx] < spaced[idx + 1] for idx in range(5)) else None


def _sanitize_json_finite(obj: Any) -> Any:
    """Recursively ensure all nested numbers are JSON-strict finite Python primitives."""
    if obj is None or isinstance(obj, bool):
        return obj
    if isinstance(obj, np.bool_):
        return bool(obj)
    if isinstance(obj, (int, np.integer)):
        return int(obj)
    if isinstance(obj, (float, np.floating)):
        fv = float(obj)
        return fv if math.isfinite(fv) else None
    if isinstance(obj, dict):
        return {k: _sanitize_json_finite(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json_finite(v) for v in obj]
    return obj


def _eps_grade(annual_eps: float | None) -> str:
    if annual_eps is None or annual_eps < 10:
        return "無"
    for threshold, grade in EPS_GRADES:
        if annual_eps >= threshold:
            return grade
    return "無"


def _tier_from_price(price: float, bounds: list[float]) -> str:
    """bounds = [b1..b5] price breakpoints for 6 tiers."""
    if not bounds or len(bounds) < 5 or not math.isfinite(price) or price <= 0.0:
        return "未知"
    if price <= bounds[0]:
        return TIERS[0]
    if price <= bounds[1]:
        return TIERS[1]
    if price <= bounds[2]:
        return TIERS[2]
    if price <= bounds[3]:
        return TIERS[3]
    if price <= bounds[4]:
        return TIERS[4]
    return TIERS[5]


def robust_six_anchors(
    values: list[float],
    min_samples: int = MIN_PE_MONTHS,
    *,
    tail_limit: int | None = 60,
) -> list[float] | None:
    """Build six empirical-quantile valuation anchors [p05, p15, p35, p65, p80, p90]."""
    clean = [
        float(v)
        for v in values
        if v is not None and math.isfinite(float(v)) and 0 < float(v) < 200
    ]
    if tail_limit is not None and tail_limit > 0:
        clean = clean[-tail_limit:]
    clean.sort()
    return _robust_six_anchors_from_sorted(clean, min_samples=min_samples)


def _scenario_guidance(method: str) -> dict[str, str]:
    return MODEL_GUIDANCE.get(
        method,
        {"applicability": "需搭配資料來源判讀", "limitations": "資料不足時不作自動推薦"},
    )


def valid_price_anchors(values: list[float] | None) -> bool:
    if not values or len(values) != 6:
        return False
    return all(float(value) > 0 for value in values) and all(
        float(values[idx]) < float(values[idx + 1]) for idx in range(5)
    )


def _next_quarters(
    recent: list[dict[str, Any]],
    annual_eps: float | None,
    *,
    fallback_year: int | None = None,
) -> list[dict[str, Any]]:
    """Split an annual estimate into four explicit future-quarter guide bars."""
    if annual_eps is None or annual_eps <= 0 or not recent:
        return []
    last = recent[-1]
    inferred_year = fallback_year or taipei_today().year
    if not last.get("year") and last.get("date"):
        try:
            inferred_year = int(str(last["date"])[:4])
        except ValueError:
            pass
    year = int(last.get("year") or inferred_year)
    quarter = int(last.get("quarter") or 4)
    values = [max(0.0, float(x.get("eps") or 0.0)) for x in recent[-4:]]
    total = sum(values)
    if len(values) == 4 and total > 0:
        seasonal = [v / total for v in values]
        weights = [(w + 0.25) / 2.0 for w in seasonal]
        scale = sum(weights) or 1.0
        weights = [w / scale for w in weights]
    else:
        weights = [0.25] * 4
    out: list[dict[str, Any]] = []
    for idx in range(4):
        quarter += 1
        if quarter > 4:
            year += 1
            quarter = 1
        out.append(
            {
                "year": year,
                "quarter": quarter,
                "label": f"{year}Q{quarter}E",
                "eps": round(float(annual_eps) * weights[idx], 2),
                "estimated": True,
            }
        )
    return out


def _pe_percentile(current_pe: float, pe_series: list[float]) -> float | None:
    if not pe_series or current_pe <= 0:
        return None
    arr = np.array(pe_series, dtype=float)
    return float((arr <= current_pe).sum() / len(arr) * 100.0)


def _load_eps_series(db: Session | None, stock_id: str, as_of: date) -> pd.DataFrame:
    if db is None:
        return pd.DataFrame()
    eps_cols = _table_columns(db, "quarterly_eps")
    if not eps_cols:
        return pd.DataFrame()
    diluted_expr = "eps_diluted" if "eps_diluted" in eps_cols else "NULL"
    year_expr = "year" if "year" in eps_cols else "NULL"
    quarter_expr = "quarter" if "quarter" in eps_cols else "NULL"
    source_expr = "source" if "source" in eps_cols else "NULL"
    source_filter = "AND LOWER(COALESCE(source, '')) <> 'pe_implied'" if "source" in eps_cols else ""
    rows = db.execute(
        text(
            f"""
            SELECT date, eps_basic, {diluted_expr}, {year_expr}, {quarter_expr}, {source_expr}
            FROM quarterly_eps
            WHERE stock_id=:sid AND date<=:d {source_filter}
            ORDER BY date
            """
        ),
        {"sid": stock_id, "d": str(as_of)},
    ).fetchall()
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame(
        rows, columns=["date", "eps_basic", "eps_diluted", "year", "quarter", "source"]
    )
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    df["eps"] = pd.to_numeric(df["eps_basic"], errors="coerce")
    df = df.dropna(subset=["date", "eps"])
    if "source" in df.columns:
        df = df[~df["source"].apply(_is_pe_implied_source)]
    return df


def _ttm_eps_at(df: pd.DataFrame, on_date: date) -> float | None:
    if df.empty:
        return None
    sub = df[df["date"] <= pd.Timestamp(on_date)]
    if sub.empty:
        return None
    if "source" in sub.columns:
        sub = sub[~sub["source"].apply(_is_pe_implied_source)]
        if sub.empty:
            return None
    has_avail = "avail_after" in sub.columns
    dates_col = sub["date"].tolist()
    eps_col = sub["eps"].tolist()
    years_col = sub["year"].tolist() if "year" in sub.columns else [None] * len(dates_col)
    quarters_col = sub["quarter"].tolist() if "quarter" in sub.columns else [None] * len(dates_col)
    avail_col = sub["avail_after"].tolist() if has_avail else [None] * len(dates_col)

    q_latest_date: dict[int, date] = {}
    q_map: dict[int, float] = {}
    for d_ts, eps_raw, y_raw, q_raw, avail_raw in zip(
        dates_col, eps_col, years_col, quarters_col, avail_col
    ):
        eps_val = _finite_float(eps_raw)
        if eps_val is None or pd.isna(d_ts):
            continue
        q_d = d_ts.date() if isinstance(d_ts, (pd.Timestamp, datetime)) else _to_date(d_ts)
        key = _resolve_quarter_key(q_d, None if pd.isna(y_raw) else y_raw, None if pd.isna(q_raw) else q_raw)
        if key is None:
            continue
        y_i, q_i = key
        try:
            avail_after = (
                avail_raw
                if (has_avail and isinstance(avail_raw, date))
                else max(q_d, _quarter_available_after(y_i, q_i))
            )
        except (TypeError, ValueError, OverflowError):
            continue
        if avail_after > on_date:
            continue
        q_idx = _quarter_index(y_i, q_i)
        prev_d = q_latest_date.get(q_idx)
        if prev_d is None or q_d >= prev_d:
            q_latest_date[q_idx] = q_d
            q_map[q_idx] = eps_val

    return _contiguous_ttm_eps(q_map, on_date)


def _finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, (bool, np.bool_)):
        return None
    try:
        fv = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return fv if math.isfinite(fv) else None


def _sanitize_row_floats(row_dict: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, val in row_dict.items():
        if isinstance(val, (float, np.floating)):
            fv = float(val)
            out[key] = fv if math.isfinite(fv) else None
        else:
            out[key] = val
    return out


def _forecast_group(db: Session, stock_id: str) -> str:
    try:
        row = db.execute(
            text("SELECT precise_group FROM stock_theme_cache WHERE stock_id=:sid"),
            {"sid": stock_id},
        ).fetchone()
        if row and row[0]:
            return str(row[0])
    except Exception:
        pass
    return ""


def _reported_eps_frame(edf: pd.DataFrame, as_of: date) -> pd.DataFrame:
    if edf.empty:
        return edf
    sub = edf[edf["date"] <= pd.Timestamp(as_of)]
    if sub.empty:
        return sub
    if "source" in sub.columns:
        sub = sub[~sub["source"].apply(_is_pe_implied_source)]
        if sub.empty:
            return sub
    if "avail_after" in sub.columns:
        out = sub[sub["avail_after"] <= as_of]
    else:
        dates_col = sub["date"].tolist()
        years_col = sub["year"].tolist() if "year" in sub.columns else [None] * len(dates_col)
        quarters_col = sub["quarter"].tolist() if "quarter" in sub.columns else [None] * len(dates_col)
        keep_mask: list[bool] = []
        avail_after: list[date] = []
        for d, y, q in zip(dates_col, years_col, quarters_col):
            try:
                q_d = d.date() if isinstance(d, (pd.Timestamp, datetime)) else _to_date(d)
                key = _resolve_quarter_key(q_d, None if pd.isna(y) else y, None if pd.isna(q) else q)
                if key is None:
                    keep_mask.append(False)
                    continue
                aa = max(q_d, _quarter_available_after(key[0], key[1]))
                if aa <= as_of:
                    keep_mask.append(True)
                    avail_after.append(aa)
                else:
                    keep_mask.append(False)
            except (TypeError, ValueError, OverflowError):
                keep_mask.append(False)
        out = sub.loc[keep_mask].copy()
        out["avail_after"] = avail_after
    return out.sort_values("date")


def _cap(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _month_end_date(ym: str) -> date:
    year_i = int(ym[:4])
    month_i = int(ym[5:7])
    if month_i == 12:
        return date(year_i, 12, 31)
    return date(year_i, month_i + 1, 1) - timedelta(days=1)


def _is_bool_like(val: Any) -> bool:
    return isinstance(val, (bool, np.bool_))


def _safe_finite_float(val: Any) -> float | None:
    if val is None or _is_bool_like(val):
        return None
    try:
        out = float(val)
    except (TypeError, ValueError, OverflowError):
        return None
    return out if math.isfinite(out) else None


def _safe_int(val: Any) -> int | None:
    if val is None or _is_bool_like(val):
        return None
    if isinstance(val, int):
        return val
    try:
        f = float(val)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(f):
        return None
    if isinstance(val, str):
        s = val.strip()
        try:
            return int(s)
        except ValueError:
            return None
    return int(f) if f.is_integer() else None


def _kline_ohlcv_filter_sql(db: Session, alias: str = "", *, require_volume: bool = True) -> str:
    try:
        cols = {
            str(r[1])
            for r in db.execute(text("PRAGMA table_info(kline_technical)")).fetchall()
            if r and len(r) > 1 and r[1]
        }
    except Exception:
        cols = set()
    prefix = f"{alias}." if alias else ""
    parts = [
        f"{prefix}date IS NOT NULL",
        f"typeof({prefix}date) = 'text'",
        f"{prefix}date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*'",
        f"{prefix}close IS NOT NULL AND typeof({prefix}close) IN ('integer', 'real') AND {prefix}close > 0 AND {prefix}close < 9e999",
    ]
    for col in ("open", "high", "low"):
        if col in cols:
            parts.append(
                f"{prefix}{col} IS NOT NULL AND typeof({prefix}{col}) IN ('integer', 'real') AND {prefix}{col} > 0 AND {prefix}{col} < 9e999"
            )
    if require_volume and "volume" in cols:
        parts.append(
            f"{prefix}volume IS NOT NULL AND typeof({prefix}volume) IN ('integer', 'real') AND {prefix}volume > 0 AND {prefix}volume < 9e999"
        )
    return " AND ".join(parts)


def _detect_split_quarantine_cutoff_ym(
    db: Session,
    as_of: date,
    *,
    years: int = 5,
    has_kline_volume: bool = True,
    stock_ids: list[str] | None = None,
) -> dict[str, str]:
    """Detect raw >35% single-session close jumps (split / capital reduction) strictly <= as_of."""
    kline_cols = _table_columns(db, "kline_technical")
    if not kline_cols:
        return {}
    try:
        start = as_of - timedelta(days=365 * years + 60)
    except OverflowError:
        start = date.min
    kline_filter = _kline_ohlcv_filter_sql(db, require_volume=has_kline_volume)
    sd_iso = start.isoformat()
    ed_iso = as_of.isoformat()
    cutoffs: dict[str, str] = {}

    if stock_ids is not None:
        scoped = list(dict.fromkeys(str(s).strip() for s in stock_ids if str(s).strip()))
        if not scoped:
            return {}
        stmt = text(
            f"""
            WITH ordered AS (
              SELECT stock_id, date, close,
                     LAG(close) OVER (PARTITION BY stock_id ORDER BY date) AS prev_close
              FROM kline_technical
              WHERE stock_id IN :sids
                AND date >= :sd AND date <= :ed
                AND {kline_filter}
            )
            SELECT stock_id, MAX(date) AS last_jump_date
            FROM ordered
            WHERE prev_close IS NOT NULL AND prev_close > 0 AND prev_close < 9e999
              AND close < 9e999
              AND ABS((CAST(close AS REAL) - CAST(prev_close AS REAL)) / CAST(prev_close AS REAL)) > :threshold
            GROUP BY stock_id
            """
        ).bindparams(bindparam("sids", expanding=True))
        for idx in range(0, len(scoped), 500):
            rows = db.execute(
                stmt,
                {
                    "sids": scoped[idx : idx + 500],
                    "sd": sd_iso,
                    "ed": ed_iso,
                    "threshold": SPLIT_JUMP_THRESHOLD,
                },
            ).fetchall()
            for r in rows:
                if r and r[0] and r[1]:
                    cutoffs[str(r[0]).strip()] = str(r[1])[:7]
    else:
        rows = db.execute(
            text(
                f"""
                WITH ordered AS (
                  SELECT stock_id, date, close,
                         LAG(close) OVER (PARTITION BY stock_id ORDER BY date) AS prev_close
                  FROM kline_technical
                  WHERE date >= :sd AND date <= :ed
                    AND {kline_filter}
                )
                SELECT stock_id, MAX(date) AS last_jump_date
                FROM ordered
                WHERE prev_close IS NOT NULL AND prev_close > 0 AND prev_close < 9e999
                  AND close < 9e999
                  AND ABS((CAST(close AS REAL) - CAST(prev_close AS REAL)) / CAST(prev_close AS REAL)) > :threshold
                GROUP BY stock_id
                """
            ),
            {"sd": sd_iso, "ed": ed_iso, "threshold": SPLIT_JUMP_THRESHOLD},
        ).fetchall()
        for r in rows:
            if r and r[0] and r[1]:
                cutoffs[str(r[0]).strip()] = str(r[1])[:7]
    return cutoffs


def _load_daily_market_valuation_and_pb_history(
    db: Session,
    as_of: date,
    *,
    pit_strict: bool = False,
) -> tuple[dict[str, dict[str, Any]], dict[str, list[float]]]:
    """Read-only, PIT-bounded loader for official PE/PB/yield and own monthly P/B history."""
    cols = _table_columns(db, "daily_market_valuation")
    if not {"date", "stock_id"} <= cols:
        return {}, {}
    try:
        latest_map = latest_daily_market_valuation_map(db, as_of=as_of)
    except Exception:
        latest_map = {}

    pb_hist_by_sid: dict[str, list[float]] = {}
    if "pb_ratio" in cols:
        as_of_ym = as_of.strftime("%Y-%m")
        ym_op = "<" if pit_strict else "<="
        try:
            pb_rows = db.execute(
                text(
                    f"""
                    SELECT stock_id, substr(date, 1, 7) AS ym, AVG(pb_ratio) AS pb_avg
                    FROM daily_market_valuation
                    WHERE date IS NOT NULL
                      AND date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*'
                      AND date <= :d
                      AND substr(date, 1, 7) {ym_op} :as_of_ym
                      AND pb_ratio IS NOT NULL
                      AND typeof(pb_ratio) IN ('integer', 'real')
                      AND pb_ratio > 0 AND pb_ratio < 50
                    GROUP BY stock_id, substr(date, 1, 7)
                    ORDER BY stock_id, ym
                    """
                ),
                {"d": as_of.isoformat(), "as_of_ym": as_of_ym},
            ).fetchall()
        except Exception:
            pb_rows = []
        grouped: dict[str, list[float]] = {}
        for r in pb_rows:
            if not r or not r[0] or r[2] is None:
                continue
            val = _safe_finite_float(r[2])
            if val is not None and 0.0 < val < 50.0:
                grouped.setdefault(str(r[0]).strip(), []).append(val)
        for sid, vals in grouped.items():
            pb_hist_by_sid[sid] = vals[-60:]
    return latest_map, pb_hist_by_sid


def _latest_valid_kline_date(db: Session, up_to: date | None = None) -> date | None:
    if not _table_columns(db, "kline_technical"):
        return None
    kline_filter = _kline_ohlcv_filter_sql(db, require_volume=True)
    params: dict[str, Any] = {}
    date_clause = ""
    if up_to is not None:
        date_clause = "AND date <= :up_to"
        params["up_to"] = up_to.isoformat()
    row = db.execute(
        text(
            f"""
            SELECT MAX(date)
            FROM kline_technical
            WHERE {kline_filter} {date_clause}
            """
        ),
        params,
    ).fetchone()
    if row and row[0]:
        try:
            return _to_date(row[0])
        except (TypeError, ValueError):
            return None
    return None


def build_monthly_pe(
    db: Session,
    years: int = 5,
    as_of: date | None = None,
) -> dict[str, Any]:
    ensure_valuation_tables(db)
    end = _to_date(as_of) if as_of is not None else taipei_today()
    start = end - timedelta(days=365 * years + 60)

    kline_filter = _kline_ohlcv_filter_sql(db, require_volume=True)
    k_rows = db.execute(
        text(
            f"""
            SELECT stock_id, substr(date, 1, 7) AS ym, AVG(close) AS close_avg
            FROM kline_technical
            WHERE date BETWEEN :sd AND :ed
              AND {kline_filter}
            GROUP BY stock_id, substr(date, 1, 7)
            ORDER BY stock_id, ym
            """
        ),
        {"sd": start.isoformat(), "ed": end.isoformat()},
    ).fetchall()
    if not k_rows:
        return {"rows_upserted": 0, "note": "no kline data"}

    monthly_by_sid: dict[str, list[tuple[str, float]]] = {}
    for sid_raw, ym_raw, avg_raw in k_rows:
        if not sid_raw or not ym_raw or avg_raw is None:
            continue
        avg_val = _safe_finite_float(avg_raw)
        if avg_val is None or avg_val <= 0:
            continue
        monthly_by_sid.setdefault(str(sid_raw), []).append((str(ym_raw), avg_val))
    if not monthly_by_sid:
        return {"rows_upserted": 0, "note": "no kline data"}

    split_cutoff_by_sid = _detect_split_quarantine_cutoff_ym(
        db, end, years=years, has_kline_volume=True
    )

    eps_cols = _table_columns(db, "quarterly_eps")
    year_expr = "year" if "year" in eps_cols else "NULL"
    quarter_expr = "quarter" if "quarter" in eps_cols else "NULL"
    source_expr = "source" if "source" in eps_cols else "NULL"
    source_filter = "AND LOWER(COALESCE(source, '')) <> 'pe_implied'" if "source" in eps_cols else ""
    eps_rows = (
        db.execute(
            text(
                f"""
                SELECT stock_id, date, eps_basic, {year_expr}, {quarter_expr}, {source_expr}
                FROM quarterly_eps
                WHERE eps_basic IS NOT NULL
                  AND date <= :ed
                  {source_filter}
                ORDER BY stock_id, date
                """
            ),
            {"ed": end.isoformat()},
        ).fetchall()
        if eps_cols
        else []
    )

    # Precompute effective availability date & quarter index once per EPS row: O(Q).
    eps_by_sid: dict[str, list[tuple[date, int, date, float]]] = {}
    for sid_raw, d_raw, eps_raw, y_raw, q_raw, src_raw in eps_rows:
        if not sid_raw or not d_raw or eps_raw is None or _is_pe_implied_source(src_raw):
            continue
        try:
            eps_val = float(eps_raw)
            if not math.isfinite(eps_val):
                continue
            q_date = date.fromisoformat(str(d_raw)[:10])
        except (TypeError, ValueError):
            continue
        if q_date > end:
            continue
        key = _resolve_quarter_key(q_date, y_raw, q_raw)
        if key is None:
            continue
        y_int, q_int = key
        try:
            avail_after = max(q_date, _quarter_available_after(y_int, q_int))
        except (TypeError, ValueError, OverflowError):
            continue
        eps_by_sid.setdefault(str(sid_raw), []).append(
            (avail_after, _quarter_index(y_int, q_int), q_date, eps_val)
        )
    for entries in eps_by_sid.values():
        entries.sort(key=lambda item: (item[0], item[2]))

    out_rows: list[dict[str, Any]] = []
    now_s = datetime.now().isoformat(timespec="seconds")
    month_end_cache: dict[str, date] = {}
    for sid, month_list in monthly_by_sid.items():
        q_entries = eps_by_sid.get(sid)
        q_len = len(q_entries) if q_entries else 0
        q_ptr = 0
        avail_q_map: dict[int, float] = {}
        avail_q_date: dict[int, date] = {}
        split_cutoff_ym = split_cutoff_by_sid.get(sid)
        for ym, close_avg in month_list:
            month_end = month_end_cache.get(ym)
            if month_end is None:
                try:
                    month_end = _month_end_date(ym)
                except (TypeError, ValueError, OverflowError):
                    continue
                month_end_cache[ym] = month_end
            eval_end = min(month_end, end)
            if q_entries:
                while q_ptr < q_len and q_entries[q_ptr][0] <= eval_end:
                    _, q_idx, q_d, eps_v = q_entries[q_ptr]
                    prev_d = avail_q_date.get(q_idx)
                    if prev_d is None or q_d >= prev_d:
                        avail_q_date[q_idx] = q_d
                        avail_q_map[q_idx] = eps_v
                    q_ptr += 1
            close_clean = close_avg if (close_avg is not None and math.isfinite(close_avg)) else None
            if split_cutoff_ym is not None and ym <= split_cutoff_ym:
                ttm = None
                pe = None
            else:
                ttm = _contiguous_ttm_eps(avail_q_map, eval_end) if avail_q_map else None
                pe_raw = (
                    (close_clean / ttm)
                    if (close_clean is not None and ttm is not None and ttm > 0)
                    else None
                )
                pe = pe_raw if (pe_raw is not None and math.isfinite(pe_raw)) else None
            out_rows.append(
                {
                    "ym": ym,
                    "stock_id": sid,
                    "close_avg": close_clean,
                    "ttm_eps": ttm,
                    "pe": pe,
                    "updated_at": now_s,
                }
            )

    sql = """
    INSERT INTO monthly_pe(ym, stock_id, close_avg, ttm_eps, pe, updated_at)
    VALUES(:ym, :stock_id, :close_avg, :ttm_eps, :pe, :updated_at)
    ON CONFLICT(ym, stock_id) DO UPDATE SET
      close_avg=excluded.close_avg,
      ttm_eps=excluded.ttm_eps,
      pe=excluded.pe,
      updated_at=excluded.updated_at
    """
    written = upsert_many(db, sql, out_rows)
    return {"rows_upserted": written, "stocks": len(monthly_by_sid)}


def estimate_eps(
    db: Session | None,
    stock_id: str,
    as_of: date | datetime | str | None = None,
    *,
    prefetched_eps: pd.DataFrame | None = None,
    prefetched_rev_yoys: list[float] | None = None,
    prefetched_consensus: dict[str, Any] | None = None,
    has_prefetched_consensus: bool = False,
    prefetched_group: str | None = None,
    prefetched_industry: str | None = None,
    pit_strict: bool = False,
) -> dict[str, Any]:
    """Build a transparent 12-month EPS estimate from reported data only.

    TTM remains the neutral baseline. When a company has multi-signal reported
    acceleration OR contraction, the model adjusts symmetrically using
    seasonality-guarded YTD run-rate and revenue YoY momentum, with conservative
    caps and non-degenerate [low, base, high] uncertainty bounds.
    """
    as_of = _to_date(as_of) if as_of is not None else taipei_today()
    if has_prefetched_consensus:
        consensus = prefetched_consensus
    elif db is not None and _table_columns(db, "forward_eps_estimate"):
        try:
            consensus = approved_consensus(db, stock_id, as_of)
        except Exception:
            consensus = None
    else:
        consensus = None
    edf = prefetched_eps if prefetched_eps is not None else _load_eps_series(db, stock_id, as_of)
    reported = _reported_eps_frame(edf, as_of)
    ttm = _ttm_eps_at(reported, as_of)

    # Deduplicate reported rows by (year, quarter) keeping latest date per quarter.
    dedup_quarters: dict[tuple[int, int], tuple[date, float, str | None]] = {}
    if not reported.empty:
        dates_col = reported["date"].tolist()
        eps_col = reported["eps"].tolist()
        years_col = reported["year"].tolist() if "year" in reported.columns else [None] * len(dates_col)
        quarters_col = reported["quarter"].tolist() if "quarter" in reported.columns else [None] * len(dates_col)
        sources_col = reported["source"].tolist() if "source" in reported.columns else [None] * len(dates_col)
        for d_ts, eps_raw, y_raw, q_raw, src_raw in zip(
            dates_col, eps_col, years_col, quarters_col, sources_col
        ):
            if _is_pe_implied_source(src_raw) or pd.isna(d_ts):
                continue
            ev = _finite_float(eps_raw)
            if ev is None:
                continue
            q_d = d_ts.date() if isinstance(d_ts, (pd.Timestamp, datetime)) else _to_date(d_ts)
            key = _resolve_quarter_key(q_d, None if pd.isna(y_raw) else y_raw, None if pd.isna(q_raw) else q_raw)
            if key is None:
                continue
            src_clean = str(src_raw).strip() if (src_raw is not None and not pd.isna(src_raw) and str(src_raw).strip()) else None
            prev = dedup_quarters.get(key)
            if prev is None or q_d >= prev[0]:
                dedup_quarters[key] = (q_d, ev, src_clean)

    ordered_q_items = sorted(
        ((y, q, d_val, ev, src_v) for (y, q), (d_val, ev, src_v) in dedup_quarters.items()),
        key=lambda item: (item[0], item[1]),
    )
    eps_quarters_count = len(ordered_q_items)
    latest_eps_quarter: str | None = None
    eps_source: str | None = None
    if ordered_q_items:
        ly, lq, _, _, lsrc = ordered_q_items[-1]
        latest_eps_quarter = f"{ly}Q{lq}"
        eps_source = lsrc

    # Seasonality-adjusted YTD annualization requiring contiguous Q1..Qk prefix.
    ytd_annualized: float | None = None
    ytd_seasonality_adjusted = False
    by_year_q: dict[int, dict[int, float]] = {}
    for y, q, _, ev, _ in ordered_q_items:
        by_year_q.setdefault(y, {})[q] = ev

    ytd_q_map = by_year_q.get(as_of.year, {})
    if ytd_q_map:
        k = len(ytd_q_map)
        if set(ytd_q_map.keys()) == set(range(1, k + 1)):
            ytd_vals = [ytd_q_map[q_i] for q_i in range(1, k + 1)]
            with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
                ytd_sum = float(sum(ytd_vals))
            if k == 4:
                if math.isfinite(ytd_sum):
                    ytd_annualized = ytd_sum
            else:
                share_lo, share_hi = {
                    1: (0.18, 0.45),
                    2: (0.35, 0.68),
                    3: (0.58, 0.88),
                }.get(k, (0.18, 0.88))
                hist_shares: list[float] = []
                prior_years = sorted((yr for yr in by_year_q if yr < as_of.year), reverse=True)
                for py in prior_years:
                    py_map = by_year_q[py]
                    if set(py_map.keys()) == {1, 2, 3, 4}:
                        ann_eps = sum(py_map[q_i] for q_i in (1, 2, 3, 4))
                        if math.isfinite(ann_eps) and ann_eps > 0.0:
                            prefix_eps = sum(py_map[q_i] for q_i in range(1, k + 1))
                            share = prefix_eps / ann_eps
                            if math.isfinite(share) and share_lo <= share <= share_hi:
                                hist_shares.append(share)
                                if len(hist_shares) >= 3:
                                    break
                if len(hist_shares) >= 2 and math.isfinite(ytd_sum) and ytd_sum > 0.0:
                    med_share = _cap(float(np.median(hist_shares)), share_lo, share_hi)
                    ytd_cand = ytd_sum / med_share
                    if math.isfinite(ytd_cand):
                        ytd_annualized = ytd_cand
                        ytd_seasonality_adjusted = True
                else:
                    if math.isfinite(ytd_sum):
                        ytd_cand = ytd_sum / float(k) * 4.0
                    else:
                        ytd_arr = np.array(ytd_vals, dtype=np.float64)
                        ytd_arr = ytd_arr[np.isfinite(ytd_arr)]
                        ytd_cand = (
                            float((ytd_arr / float(ytd_arr.size)).sum()) * 4.0
                            if ytd_arr.size > 0
                            else float("nan")
                        )
                    if math.isfinite(ytd_cand):
                        ytd_annualized = ytd_cand

    latest_eps: float | None = None
    previous_eps: float | None = None
    same_quarter_last_year: float | None = None
    qoq_growth_pct: float | None = None
    yoy_growth_pct: float | None = None
    if ordered_q_items:
        ly, lq, _, l_eps, _ = ordered_q_items[-1]
        latest_eps = l_eps
        if len(ordered_q_items) >= 2:
            previous_eps = ordered_q_items[-2][3]
            if latest_eps is not None and previous_eps is not None and abs(previous_eps) >= 0.25:
                qoq_cand = (latest_eps - previous_eps) / abs(previous_eps) * 100.0
                if math.isfinite(qoq_cand):
                    qoq_growth_pct = qoq_cand
        same_last_yr = by_year_q.get(ly - 1, {}).get(lq)
        if same_last_yr is not None:
            same_quarter_last_year = same_last_yr
            if latest_eps is not None and abs(same_quarter_last_year) >= 0.25:
                yoy_cand = (latest_eps - same_quarter_last_year) / abs(same_quarter_last_year) * 100.0
                if math.isfinite(yoy_cand):
                    yoy_growth_pct = yoy_cand

    if prefetched_rev_yoys is not None:
        yoys = [fv for v in prefetched_rev_yoys if (fv := _finite_float(v)) is not None]
    elif db is not None:
        rev_cols = _table_columns(db, "monthly_revenue")
        yoys = []
        if rev_cols:
            rev_expr = "revenue" if "revenue" in rev_cols else "NULL"
            ry_expr = "revenue_year" if "revenue_year" in rev_cols else "NULL"
            rm_expr = "revenue_month" if "revenue_month" in rev_cols else "NULL"
            yoy_expr = "yoy_pct" if "yoy_pct" in rev_cols else "NULL"
            rev_rows = db.execute(
                text(
                    f"""
                    SELECT date, {rev_expr}, {ry_expr}, {rm_expr}, {yoy_expr}
                    FROM monthly_revenue
                    WHERE stock_id=:sid AND date<=:d
                    ORDER BY date DESC
                    """
                ),
                {"sid": stock_id, "d": as_of.isoformat()},
            ).fetchall()
            rev_entries: list[tuple[date, int, int, Any, Any]] = []
            for r in rev_rows:
                if not r or r[0] is None:
                    continue
                try:
                    d_obj = _to_date(r[0])
                except (TypeError, ValueError):
                    continue
                ym_resolved = _resolve_revenue_ym(d_obj, r[2], r[3])
                if ym_resolved is None:
                    continue
                y_int, m_int = ym_resolved
                rev_entries.append((d_obj, y_int, m_int, r[1], r[4]))
            _, yoys = _extract_revenue_signals(rev_entries, as_of)
    else:
        yoys = []

    if len(yoys) >= 3:
        raw_yoy_avg = sum(yoys[:3]) / 3.0
        if not math.isfinite(raw_yoy_avg):
            raw_yoy_avg = sum(y / 3.0 for y in yoys[:3])
        revenue_avg_yoy: float | None = raw_yoy_avg if math.isfinite(raw_yoy_avg) else None
    else:
        revenue_avg_yoy = None

    precise_group = prefetched_group if prefetched_group is not None else _forecast_group(db, stock_id)
    industry_norm = normalize_industry(prefetched_industry) if prefetched_industry else ""
    is_cyclical = (
        any(marker in precise_group for marker in CYCLICAL_GROUP_MARKERS)
        or industry_norm in CYCLICAL_INDUSTRIES
    )
    is_lumpy = any(
        marker in precise_group or marker in industry_norm
        for marker in LUMPY_INDUSTRY_MARKERS
    )
    is_financial = (
        "金融保險" in industry_norm
        or any(marker in precise_group for marker in FINANCIAL_GROUP_MARKERS)
    )
    max_upward_factor = 1.45 if is_cyclical else (1.50 if is_lumpy else 1.80)

    revenue_adjusted: float | None = None
    if (
        not is_financial
        and ttm is not None
        and math.isfinite(ttm)
        and ttm > 0
        and revenue_avg_yoy is not None
    ):
        factor = _cap(1.0 + (revenue_avg_yoy / 100.0) * 0.5, 0.45, max_upward_factor)
        rev_adj_cand = ttm * factor
        if math.isfinite(rev_adj_cand):
            revenue_adjusted = rev_adj_cand

    # Gate ALL positive acceleration signals on latest_eps > 0 so loss-making
    # quarters (e.g. -0.30 -> -0.10) never accumulate acceleration signals.
    is_profitable_latest = latest_eps is not None and latest_eps > 0.0
    signal_count = 0
    if is_profitable_latest:
        if (
            ytd_annualized is not None
            and ttm is not None
            and ytd_annualized > 0
            and (ttm <= 0 or ytd_annualized > ttm * 1.15)
        ):
            signal_count += 1
        if qoq_growth_pct is not None and qoq_growth_pct >= 25:
            signal_count += 1
        if (
            same_quarter_last_year is not None
            and same_quarter_last_year <= 0
            and latest_eps > 0
        ) or (yoy_growth_pct is not None and yoy_growth_pct >= 25):
            signal_count += 1
        if not is_financial and revenue_avg_yoy is not None and revenue_avg_yoy >= 30:
            signal_count += 1
        if is_cyclical and signal_count >= 2:
            signal_count += 1

    # Symmetric downside contraction signals when TTM is still positive.
    downside_signal_count = 0
    if ttm is not None and math.isfinite(ttm) and ttm > 0.0:
        if ytd_annualized is not None and (ytd_annualized <= 0.0 or ytd_annualized < ttm * 0.85):
            downside_signal_count += 1
        if (qoq_growth_pct is not None and qoq_growth_pct <= -25.0) or (
            latest_eps is not None and latest_eps <= 0.0
        ):
            downside_signal_count += 1
        if (yoy_growth_pct is not None and yoy_growth_pct <= -25.0) or (
            same_quarter_last_year is not None
            and same_quarter_last_year > 0.0
            and latest_eps is not None
            and latest_eps <= 0.0
        ):
            downside_signal_count += 1
        if not is_financial and revenue_avg_yoy is not None and revenue_avg_yoy <= -15.0:
            downside_signal_count += 1

    forecast_eps = ttm
    forecast_method = DEFAULT_FORECAST_METHOD
    if forecast_eps is None and ytd_annualized is not None:
        forecast_eps = ytd_annualized
        forecast_method = "ytd_annualized"
    elif forecast_eps is None and revenue_adjusted is not None:
        forecast_eps = revenue_adjusted
        forecast_method = "revenue_adjusted"

    upward_fired = False
    if forecast_eps is not None and ytd_annualized is not None and signal_count >= 2:
        capped_ytd = (
            min(ytd_annualized, float(ttm) * max_upward_factor)
            if (ttm is not None and math.isfinite(ttm) and ttm > 0.0)
            else ytd_annualized
        )
        if capped_ytd > forecast_eps:
            forecast_eps = capped_ytd
            forecast_method = "reported_run_rate"
            upward_fired = True

    if (
        not is_financial
        and forecast_eps is not None
        and revenue_adjusted is not None
        and is_cyclical
        and is_profitable_latest
        and revenue_avg_yoy is not None
        and revenue_avg_yoy >= 80
        and signal_count >= 3
        and revenue_adjusted > forecast_eps
    ):
        forecast_eps = revenue_adjusted
        forecast_method = "cyclical_revenue_run_rate"
        upward_fired = True
    elif (
        not is_financial
        and forecast_eps is not None
        and revenue_adjusted is not None
        and is_profitable_latest
        and revenue_avg_yoy is not None
        and revenue_avg_yoy >= 60
        and signal_count >= 3
        and revenue_adjusted > forecast_eps
    ):
        forecast_eps = revenue_adjusted
        forecast_method = "revenue_run_rate"
        upward_fired = True

    # Symmetric downside adjustment when no upward run-rate fired and >= 2 contraction signals fire.
    if (
        not upward_fired
        and ttm is not None
        and math.isfinite(ttm)
        and ttm > 0.0
        and forecast_eps is not None
        and downside_signal_count >= 2
    ):
        if (
            ytd_annualized is not None
            and 0.0 < ytd_annualized < ttm * 0.85
            and (
                revenue_avg_yoy is None
                or revenue_avg_yoy <= -10.0
                or (yoy_growth_pct is not None and yoy_growth_pct <= -25.0)
            )
        ):
            forecast_eps = ytd_annualized
            forecast_method = "deteriorating_run_rate"
        if (
            revenue_adjusted is not None
            and revenue_avg_yoy is not None
            and revenue_avg_yoy <= -20.0
            and 0.0 < revenue_adjusted < forecast_eps
        ):
            forecast_eps = revenue_adjusted
            forecast_method = "downward_revenue_run_rate"
        if (
            ytd_annualized is not None
            and ytd_annualized <= 0.0
            and forecast_method == DEFAULT_FORECAST_METHOD
        ):
            if revenue_adjusted is not None and 0.0 < revenue_adjusted < ttm:
                forecast_eps = revenue_adjusted
                forecast_method = "downward_revenue_run_rate"
            else:
                forecast_eps = ttm * 0.65
                forecast_method = "deteriorating_run_rate"

    risk_flags: list[str] = []
    if (
        forecast_method in {"downward_revenue_run_rate", "deteriorating_run_rate"}
        or downside_signal_count >= 2
    ):
        risk_flags.append("earnings_deceleration")
    if (
        forecast_method in {"reported_run_rate", "revenue_run_rate", "cyclical_revenue_run_rate"}
        and ttm is not None
        and math.isfinite(ttm)
        and ttm > 0.0
        and forecast_eps is not None
        and math.isfinite(float(forecast_eps))
        and float(forecast_eps) >= float(ttm) * 1.30
    ):
        risk_flags.append("aggressive_run_rate_extrapolation")

    forecast_low_eps: float | None = None
    forecast_high_eps: float | None = None
    forecast_confidence = "low"
    if forecast_eps is not None and not math.isfinite(float(forecast_eps)):
        forecast_eps = None
    if forecast_eps is not None and forecast_eps > 0.0:
        q_cv: float | None = None
        if len(ordered_q_items) >= 4:
            q_vals = [item[3] for item in ordered_q_items[-8:]]
            q_mean = float(np.mean(q_vals))
            q_std = float(np.std(q_vals))
            if math.isfinite(q_mean) and math.isfinite(q_std) and abs(q_mean) > 0.1:
                q_cv = _cap((q_std / abs(q_mean)) * 0.35, 0.08, 0.30)
        base_down = max(0.25 if is_cyclical else 0.15, q_cv or 0.0)
        base_up = max(0.20 if is_cyclical else 0.12, (q_cv * 0.85) if q_cv is not None else 0.0)
        feps = float(forecast_eps)

        if forecast_method in {"reported_run_rate", "revenue_run_rate", "cyclical_revenue_run_rate"}:
            upside_bonus = 0.0
            if signal_count >= 2:
                upside_bonus += 0.08
            if is_cyclical and revenue_avg_yoy is not None and revenue_avg_yoy >= 80:
                upside_bonus += 0.08
            if qoq_growth_pct is not None and qoq_growth_pct >= 50:
                upside_bonus += 0.06
            low_cand = feps * (1.0 - base_down)
            if ttm is not None and math.isfinite(ttm) and ttm > 0.0:
                ttm_floor = max(float(ttm) * 0.90, feps * (0.55 if is_cyclical else 0.75))
                low_cand = min(low_cand, ttm_floor)
            low_cand = max(feps * 0.35, min(low_cand, feps * 0.95))
            high_cand = feps * min(1.0 + base_up + upside_bonus, 1.35)
        elif forecast_method in {"downward_revenue_run_rate", "deteriorating_run_rate"}:
            low_cand = feps * (0.65 if is_cyclical else 0.75)
            high_cand = feps * (1.0 + base_up)
            if ttm is not None and math.isfinite(ttm) and float(ttm) > feps:
                high_cand = max(high_cand, min(float(ttm), feps * 1.25))
        else:
            low_cand = feps * (1.0 - base_down)
            high_cand = feps * (1.0 + base_up)

        # Guarantee strict 0 < forecast_low_eps < forecast_eps < forecast_high_eps.
        if not math.isfinite(low_cand) or low_cand <= 0.0 or low_cand >= feps:
            low_cand = feps * 0.85
        if not math.isfinite(high_cand) or high_cand <= feps:
            high_cand = feps * 1.15
        forecast_low_eps = low_cand if math.isfinite(low_cand) else None
        forecast_high_eps = high_cand if math.isfinite(high_cand) else None

        if signal_count >= 4 and yoys:
            forecast_confidence = "medium"
        elif signal_count >= 2 or downside_signal_count >= 2:
            forecast_confidence = "low_medium"

    target_period = f"next_12_months_from_{as_of}"
    if consensus and consensus.get("is_recommended"):
        c_med = _finite_float(consensus.get("median_eps"))
        c_low = _finite_float(consensus.get("low_eps"))
        c_high = _finite_float(consensus.get("high_eps"))
        if c_med is not None and c_med > 0:
            forecast_eps = c_med
            forecast_low_eps = c_low if (c_low is not None and c_low > 0) else c_med
            forecast_high_eps = c_high if (c_high is not None and c_high > 0) else c_med
            forecast_method = "analyst_consensus"
            forecast_confidence = str(consensus.get("confidence") or "medium")
            target_period = str(consensus.get("target_period") or as_of.year + 1)

    recent_eps = []
    if ordered_q_items:
        for y, q, q_d, r_eps, r_src in ordered_q_items[-8:]:
            recent_eps.append(
                {
                    "date": q_d.isoformat(),
                    "eps": r_eps,
                    "year": y,
                    "quarter": q,
                    "source": r_src,
                }
            )

    scenario_defs = [
        ("base", "自動推薦", forecast_eps, forecast_method, forecast_confidence, target_period, True),
        (
            "consensus",
            "法人共識",
            consensus.get("median_eps") if consensus else None,
            "analyst_consensus",
            consensus.get("confidence") if consensus else "reference_only",
            str(consensus.get("target_period")) if consensus else "",
            False,
        ),
        ("ttm", "近四季 TTM", ttm, "ttm", "reported", "TTM", False),
        ("reported", "公告季年化", ytd_annualized, "ytd_annualized", "reported", str(as_of.year), False),
        ("revenue", "營收動能", revenue_adjusted, "revenue_adjusted", "low_medium", "next_12_months", False),
        ("high", "景氣上緣", forecast_high_eps, "cycle_high", forecast_confidence, target_period, False),
    ]
    forecast_scenarios = []
    seen: set[tuple[str, float]] = set()
    for scenario_id, label, eps_value, method, confidence, scenario_period, recommended in scenario_defs:
        ev = _finite_float(eps_value)
        if ev is None or ev <= 0:
            continue
        key = (str(method), round(ev, 4))
        if key in seen and scenario_id != "base":
            continue
        seen.add(key)
        forecast_scenarios.append(
            {
                "id": scenario_id,
                "label": label,
                "eps": round(ev, 4),
                "method": method,
                "confidence": confidence,
                "target_period": scenario_period,
                "source_count": int(consensus.get("source_count") or 0) if method == "analyst_consensus" and consensus else 0,
                "recommended": recommended,
                **_scenario_guidance(method),
                "future_quarters": _next_quarters(recent_eps, ev, fallback_year=as_of.year),
            }
        )

    return {
        "stock_id": stock_id,
        "as_of": str(as_of),
        "ttm": ttm,
        "ytd_annualized": ytd_annualized,
        "ytd_seasonality_adjusted": ytd_seasonality_adjusted,
        "revenue_adjusted": revenue_adjusted,
        "revenue_avg_yoy": revenue_avg_yoy,
        "revenue_samples": len(yoys),
        "precise_group": precise_group,
        "is_cyclical": is_cyclical,
        "latest_quarter_eps": latest_eps,
        "previous_quarter_eps": previous_eps,
        "same_quarter_last_year_eps": same_quarter_last_year,
        "qoq_growth_pct": qoq_growth_pct,
        "yoy_growth_pct": yoy_growth_pct,
        "forecast_eps": forecast_eps,
        "forecast_low_eps": forecast_low_eps,
        "forecast_high_eps": forecast_high_eps,
        "forecast_confidence": forecast_confidence,
        "forecast_signal_count": signal_count,
        "downside_signal_count": downside_signal_count,
        "forecast_method": forecast_method,
        "target_period": target_period,
        "risk_flags": risk_flags,
        "latest_eps_quarter": latest_eps_quarter,
        "eps_quarters_count": eps_quarters_count,
        "eps_source": eps_source,
        "consensus": consensus,
        "forecast_scenarios": forecast_scenarios,
        "future_quarters": _next_quarters(recent_eps, forecast_eps, fallback_year=as_of.year),
        "recent_quarters": recent_eps,
    }


def _prepare_peer_pools(
    raw_pools: dict[str, list[tuple[float, str]]],
) -> dict[str, tuple[list[tuple[float, str]], set[str]]]:
    prepared: dict[str, tuple[list[tuple[float, str]], set[str]]] = {}
    for key, pairs in raw_pools.items():
        if not pairs:
            continue
        sorted_pairs = sorted(pairs, key=lambda item: item[0])
        members = {sid for _, sid in sorted_pairs}
        prepared[key] = (sorted_pairs, members)
    return prepared


def _loo_peer_anchors(
    prepared_pools: dict[str, tuple[list[tuple[float, str]], set[str]]],
    full_cache: dict[tuple[str, int], tuple[list[float] | None, list[float]]],
    group_key: str,
    sid: str,
    min_peers: int,
) -> tuple[list[float], list[float], int] | None:
    """True leave-one-out peer anchors requiring strictly >= min_peers OTHER peers."""
    if not group_key or group_key not in prepared_pools:
        return None
    sorted_pairs, members = prepared_pools[group_key]
    if sid in members:
        if len(sorted_pairs) - 1 < min_peers:
            return None
        loo_vals = [val for val, peer_sid in sorted_pairs if peer_sid != sid]
        anchors = _robust_six_anchors_from_sorted(loo_vals, min_peers)
        if not anchors:
            return None
        return anchors, loo_vals, len(loo_vals)
    if len(sorted_pairs) < min_peers:
        return None
    cache_key = (group_key, min_peers)
    cached = full_cache.get(cache_key)
    if cached is None:
        all_vals = [val for val, _ in sorted_pairs]
        anchors = _robust_six_anchors_from_sorted(all_vals, min_peers)
        full_cache[cache_key] = (anchors, all_vals)
    else:
        anchors, all_vals = cached
    if not anchors:
        return None
    return anchors, all_vals, len(all_vals)


def _calibrate_eps_against_official_pe(
    *,
    sid: str,
    name: str,
    est: dict[str, Any],
    current_close: float | None,
    official_pe: float | None,
    has_split_cutoff: bool,
    as_of_year: int | None = None,
) -> bool:
    """Calibrate unadjusted pre-split / par-value-change TTM & forecast EPS using exchange official P/E.

    Taiwan stocks changing par value (marked with `*` / `＊`) or undergoing large splits can temporarily
    have post-split share prices paired with unadjusted pre-split quarterly EPS from MOPS/FinMind, causing
    artificial 2x-10x overstatements of EPS and fair value. Cross-checking against official TWSE/TPEx P/E
    corrects the unit scale before peer pools and price bands are computed.
    """
    _ = sid
    if current_close is None or not math.isfinite(float(current_close)) or float(current_close) <= 0.0:
        return False
    if official_pe is None or not math.isfinite(float(official_pe)):
        return False
    off_pe = float(official_pe)
    if off_pe < 0.5 or off_pe > 150.0:
        return False
    ttm = _safe_finite_float(est.get("ttm"))
    if ttm is None or ttm <= 0.0:
        return False
    raw_ttm_pe = float(current_close) / float(ttm)
    if not math.isfinite(raw_ttm_pe) or raw_ttm_pe <= 0.0:
        return False
    ratio = off_pe / raw_ttm_pe
    if not math.isfinite(ratio) or ratio <= 0.0:
        return False
    diverg = max(ratio, 1.0 / ratio)
    is_par_change = ("*" in str(name or "")) or ("＊" in str(name or ""))
    should_calibrate = (
        ((is_par_change or has_split_cutoff) and diverg >= 1.55)
        or (off_pe <= 120.0 and diverg >= 2.2)
    )
    if not should_calibrate:
        return False
    implied_ttm = float(current_close) / off_pe
    if not math.isfinite(implied_ttm) or implied_ttm <= 0.0:
        return False

    est["ttm"] = implied_ttm
    est["official_pe_eps_calibrated"] = True
    risk_flags = list(est.get("risk_flags") or [])
    if "official_pe_eps_calibrated" not in risk_flags:
        risk_flags.append("official_pe_eps_calibrated")

    if est.get("forecast_method") != "analyst_consensus":
        is_cyc = bool(est.get("is_cyclical"))
        down = 0.25 if is_cyc else 0.15
        up = 0.20 if is_cyc else 0.12
        low_eps = implied_ttm * (1.0 - down)
        high_eps = implied_ttm * (1.0 + up)
        est["forecast_eps"] = implied_ttm
        est["forecast_low_eps"] = low_eps
        est["forecast_high_eps"] = high_eps
        est["forecast_method"] = DEFAULT_FORECAST_METHOD
        est["forecast_confidence"] = "low"
        est["ytd_annualized"] = None
        est["revenue_adjusted"] = None
        risk_flags = [f for f in risk_flags if f != "aggressive_run_rate_extrapolation"]

        recent_eps = est.get("recent_quarters") or []
        consensus = est.get("consensus")
        target_period = str(est.get("target_period") or "")
        rebuilt_scenarios = []
        scenario_defs = [
            ("base", "自動推薦", implied_ttm, DEFAULT_FORECAST_METHOD, "low", target_period, True),
            (
                "consensus",
                "法人共識",
                consensus.get("median_eps") if isinstance(consensus, dict) else None,
                "analyst_consensus",
                consensus.get("confidence") if isinstance(consensus, dict) else "reference_only",
                str(consensus.get("target_period")) if isinstance(consensus, dict) else "",
                False,
            ),
            ("high", "景氣上緣", high_eps, "cycle_high", "low", target_period, False),
        ]
        seen_sc: set[tuple[str, float]] = set()
        for sc_id, sc_label, ev_raw, sc_method, sc_conf, sc_period, sc_rec in scenario_defs:
            ev = _finite_float(ev_raw)
            if ev is None or ev <= 0.0:
                continue
            key = (str(sc_method), round(ev, 4))
            if key in seen_sc and sc_id != "base":
                continue
            seen_sc.add(key)
            rebuilt_scenarios.append(
                {
                    "id": sc_id,
                    "label": sc_label,
                    "eps": round(ev, 4),
                    "method": sc_method,
                    "confidence": sc_conf,
                    "target_period": sc_period,
                    "source_count": (
                        int(consensus.get("source_count") or 0)
                        if sc_method == "analyst_consensus" and isinstance(consensus, dict)
                        else 0
                    ),
                    "recommended": sc_rec,
                    **_scenario_guidance(sc_method),
                    "future_quarters": _next_quarters(recent_eps, ev, fallback_year=as_of_year),
                }
            )
        est["forecast_scenarios"] = rebuilt_scenarios
        est["future_quarters"] = _next_quarters(recent_eps, implied_ttm, fallback_year=as_of_year)

    est["risk_flags"] = risk_flags
    return True


def _compute_valuation_records(
    *,
    all_sids: set[str],
    as_of: date,
    close_map: dict[str, float],
    stock_meta: dict[str, dict[str, str]],
    pe_by_sid: dict[str, list[float]],
    eps_by_sid: dict[str, pd.DataFrame],
    rev_yoys_by_sid: dict[str, list[float]],
    revenue_map: dict[str, float],
    capital_map: dict[str, float],
    consensus_by_sid: dict[str, dict[str, Any]],
    now_s: str | None = None,
    market_val_map: dict[str, dict[str, Any]] | None = None,
    pb_hist_by_sid: dict[str, list[float]] | None = None,
    catalyst_sids: set[str] | None = None,
    cb_dilution_sids: set[str] | None = None,
    split_cutoff_by_sid: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Pure, zero-DB valuation scoring kernel shared by rebuild_valuation_snapshot and evaluate_valuation_pit."""
    empty_eps_df = pd.DataFrame()
    snap_rows: list[dict[str, Any]] = []
    ts_now = now_s or datetime.now().isoformat(timespec="seconds")
    mv_map = market_val_map or {}
    pb_hist_map = pb_hist_by_sid or {}
    cat_set = catalyst_sids or set()
    cb_set = cb_dilution_sids or set()
    split_map = split_cutoff_by_sid or {}

    inputs: dict[str, dict[str, Any]] = {}
    raw_precise_peers: dict[str, list[tuple[float, str]]] = {}
    raw_industry_peers: dict[str, list[tuple[float, str]]] = {}
    raw_precise_ps: dict[str, list[tuple[float, str]]] = {}
    raw_industry_ps: dict[str, list[tuple[float, str]]] = {}
    raw_precise_pb: dict[str, list[tuple[float, str]]] = {}
    raw_industry_pb: dict[str, list[tuple[float, str]]] = {}

    for sid in sorted(all_sids):
        valid_pe = pe_by_sid.get(sid, [])
        current_close = close_map.get(sid)
        raw_meta = stock_meta.get(sid) or {"name": "", "industry": "", "precise_group": ""}
        norm_ind = normalize_industry(raw_meta.get("industry"))
        precise_grp = str(raw_meta.get("precise_group") or "").strip()
        meta = {
            "name": str(raw_meta.get("name") or ""),
            "industry": norm_ind,
            "precise_group": precise_grp,
        }
        est = estimate_eps(
            None,
            sid,
            as_of,
            prefetched_eps=eps_by_sid.get(sid, empty_eps_df),
            prefetched_rev_yoys=rev_yoys_by_sid.get(sid, []),
            prefetched_consensus=consensus_by_sid.get(sid),
            has_prefetched_consensus=True,
            prefetched_group=precise_grp,
            prefetched_industry=norm_ind,
        )
        mv_info = mv_map.get(sid) or {}
        pb_val = _safe_finite_float(mv_info.get("pb_ratio"))
        if pb_val is not None and pb_val <= 0.0:
            pb_val = None
        yld_val = _safe_finite_float(mv_info.get("dividend_yield"))
        if yld_val is not None and yld_val < 0.0:
            yld_val = None
        off_pe_val = _safe_finite_float(mv_info.get("official_pe"))
        if off_pe_val is not None and off_pe_val <= 0.0:
            off_pe_val = None

        _calibrate_eps_against_official_pe(
            sid=sid,
            name=meta["name"],
            est=est,
            current_close=current_close,
            official_pe=off_pe_val,
            has_split_cutoff=(sid in split_map),
            as_of_year=as_of.year,
        )

        revenue = revenue_map.get(sid)
        shares = capital_map.get(sid)
        current_ps: float | None = None
        if current_close and revenue and shares:
            ps_raw = float(current_close) * float(shares) / float(revenue)
            if math.isfinite(ps_raw) and ps_raw > 0.0:
                current_ps = round(ps_raw, 4)
                if ps_raw < 200.0:
                    if precise_grp:
                        raw_precise_ps.setdefault(precise_grp, []).append((ps_raw, sid))
                    if norm_ind:
                        raw_industry_ps.setdefault(norm_ind, []).append((ps_raw, sid))

        forecast_eps = est.get("forecast_eps")
        if current_close and forecast_eps and float(forecast_eps) > 0:
            peer_pe = float(current_close) / float(forecast_eps)
            if math.isfinite(peer_pe) and 0.0 < peer_pe < 200.0:
                if precise_grp:
                    raw_precise_peers.setdefault(precise_grp, []).append((peer_pe, sid))
                if norm_ind:
                    raw_industry_peers.setdefault(norm_ind, []).append((peer_pe, sid))

        if pb_val is not None and 0.0 < pb_val < 50.0:
            if precise_grp:
                raw_precise_pb.setdefault(precise_grp, []).append((pb_val, sid))
            if norm_ind:
                raw_industry_pb.setdefault(norm_ind, []).append((pb_val, sid))

        inputs[sid] = {
            "valid_pe": valid_pe,
            "months_covered": len(valid_pe),
            "current_close": current_close,
            "est": est,
            "meta": meta,
            "revenue": revenue,
            "shares": shares,
            "current_ps": current_ps,
            "pb_ratio": pb_val,
            "dividend_yield": yld_val,
            "official_pe": off_pe_val,
        }

    precise_peers = _prepare_peer_pools(raw_precise_peers)
    industry_peers = _prepare_peer_pools(raw_industry_peers)
    precise_ps = _prepare_peer_pools(raw_precise_ps)
    industry_ps = _prepare_peer_pools(raw_industry_ps)
    precise_pb = _prepare_peer_pools(raw_precise_pb)
    industry_pb = _prepare_peer_pools(raw_industry_pb)

    pe_prec_cache: dict[tuple[str, int], tuple[list[float] | None, list[float]]] = {}
    pe_ind_cache: dict[tuple[str, int], tuple[list[float] | None, list[float]]] = {}
    ps_prec_cache: dict[tuple[str, int], tuple[list[float] | None, list[float]]] = {}
    ps_ind_cache: dict[tuple[str, int], tuple[list[float] | None, list[float]]] = {}
    pb_prec_cache: dict[tuple[str, int], tuple[list[float] | None, list[float]]] = {}
    pb_ind_cache: dict[tuple[str, int], tuple[list[float] | None, list[float]]] = {}

    for sid in sorted(inputs):
        item = inputs[sid]
        valid_pe = item["valid_pe"]
        months_covered = item["months_covered"]
        current_close = item["current_close"]
        est = item["est"]
        meta = item["meta"]
        forecast_eps = est.get("forecast_eps")
        forecast_method = est.get("forecast_method", DEFAULT_FORECAST_METHOD)
        forecast_low_eps = est.get("forecast_low_eps")
        forecast_high_eps = est.get("forecast_high_eps")
        forecast_confidence = est.get("forecast_confidence", "low")
        forecast_signal_count = int(est.get("forecast_signal_count") or 0)
        ttm = est.get("ttm")
        annual_eps = forecast_eps
        consensus = est.get("consensus")
        shares = item.get("shares")
        revenue = item.get("revenue")
        current_ps = item.get("current_ps")
        pb_ratio = item.get("pb_ratio")
        dividend_yield = item.get("dividend_yield")
        official_pe = item.get("official_pe")

        status = "insufficient_peers"
        status_reason = "找不到足量可比公司"
        tier = "未知"
        pe_q: list[float | None] = [None] * 5
        price_b: list[float | None] = [None] * 5
        anchors: list[float] | None = None
        price_anchors: list[float] | None = None
        pe_pct: float | None = None
        peer_pe_pct: float | None = None
        used_peer_pe_pool: list[float] | None = None
        cycle_tier = "未知"
        valuation_method = ""
        band_metric = ""
        band_source = ""
        peer_count = 0
        target_period = str(est.get("target_period") or "")

        # Pre-compute P/B band (own history -> precise_group LOO -> industry LOO) so asset-heavy,
        # cyclical-extreme, and loss-making fallback stocks can promote P/B to primary valuation.
        pb_reference: dict[str, Any] | None = None
        pb_src = "spot_only"
        pb_anchors: list[float] | None = None
        pb_pa: list[float] | None = None
        pb_price_bounds: list[float] = []
        pb_peer_count = 0
        pb_tier: str | None = None
        pb_fair_price: float | None = None
        pb_implied_bps: float | None = None
        if pb_ratio is not None and pb_ratio > 0.0 and current_close is not None and float(current_close) > 0.0:
            implied_bps_raw = float(current_close) / float(pb_ratio)
            if math.isfinite(implied_bps_raw) and implied_bps_raw > 0.0:
                pb_implied_bps = round(implied_bps_raw, 2)
                own_pb_hist = pb_hist_map.get(sid, [])
                own_pb_anchors = robust_six_anchors(own_pb_hist)
                if own_pb_anchors:
                    pb_anchors = own_pb_anchors
                    pb_src = "own_history"
                    pb_peer_count = len(own_pb_hist)
                else:
                    pb_prec_res = _loo_peer_anchors(
                        precise_pb, pb_prec_cache, meta["precise_group"], sid, MIN_PB_PRECISE_PEERS
                    )
                    if pb_prec_res is not None:
                        pb_anchors, _, pb_peer_count = pb_prec_res
                        pb_src = "precise_group"
                    else:
                        pb_ind_res = _loo_peer_anchors(
                            industry_pb, pb_ind_cache, meta["industry"], sid, MIN_PB_INDUSTRY_PEERS
                        )
                        if pb_ind_res is not None:
                            pb_anchors, _, pb_peer_count = pb_ind_res
                            pb_src = "industry"

                if pb_anchors:
                    raw_pb_pa = [float(a) * implied_bps_raw for a in pb_anchors]
                    if all(math.isfinite(x) for x in raw_pb_pa):
                        cand_pb_pa = [round(x, 2) for x in raw_pb_pa]
                        if valid_price_anchors(cand_pb_pa):
                            pb_pa = cand_pb_pa
                            pb_price_bounds = pb_pa[1:]
                            pb_tier = _tier_from_price(float(current_close), pb_price_bounds)
                            pb_fp = (pb_pa[2] + pb_pa[3]) / 2.0
                            pb_fair_price = round(pb_fp, 2) if math.isfinite(pb_fp) else None
                        else:
                            pb_anchors = None
                            pb_src = "spot_only"
                            pb_peer_count = 0
                    else:
                        pb_anchors = None
                        pb_src = "spot_only"
                        pb_peer_count = 0

        pb_has_valid_band = bool(pb_anchors and pb_pa and len(pb_price_bounds) == 5)
        has_positive_eps = forecast_eps is not None and float(forecast_eps) > 0.0
        is_pb_preferred_industry = meta["industry"] in PB_PREFERRED_INDUSTRIES
        fwd_pe_chk: float | None = None
        ttm_pe_chk: float | None = None
        if current_close is not None and float(current_close) > 0.0 and has_positive_eps:
            cand_fwd = float(current_close) / float(forecast_eps)
            if math.isfinite(cand_fwd) and cand_fwd > 0.0:
                fwd_pe_chk = cand_fwd
            if ttm is not None and math.isfinite(float(ttm)) and float(ttm) > 0.0:
                cand_ttm = float(current_close) / float(ttm)
                if math.isfinite(cand_ttm) and cand_ttm > 0.0:
                    ttm_pe_chk = cand_ttm

        has_healthy_own_pe = bool(
            has_positive_eps
            and months_covered >= MIN_PE_MONTHS
            and fwd_pe_chk is not None
            and 6.0 <= fwd_pe_chk <= 30.0
            and (ttm_pe_chk is None or 6.0 <= ttm_pe_chk <= 30.0)
        )
        should_promote_industry_pb = is_pb_preferred_industry and (
            pb_src == "own_history" or not has_healthy_own_pe
        )
        is_cyclical_extreme = False
        if est.get("is_cyclical") and current_close is not None and float(current_close) > 0.0:
            if not has_positive_eps:
                is_cyclical_extreme = True
            elif (
                (fwd_pe_chk is not None and (fwd_pe_chk < 6.0 or fwd_pe_chk > 40.0))
                or (ttm_pe_chk is not None and (ttm_pe_chk < 6.0 or ttm_pe_chk > 40.0))
            ):
                is_cyclical_extreme = True
        is_windfall_pe_trap = bool(
            has_positive_eps
            and (
                (fwd_pe_chk is not None and fwd_pe_chk < 4.5)
                or (ttm_pe_chk is not None and ttm_pe_chk < 4.5)
            )
        )

        pb_replaced_positive_pe = False

        def _promote_pb_primary(reason_mode: str) -> None:
            nonlocal status, status_reason, valuation_method, band_metric, band_source
            nonlocal peer_count, anchors, price_anchors, pe_q, price_b, target_period
            nonlocal pb_replaced_positive_pe
            assert pb_anchors is not None and pb_pa is not None
            anchors = list(pb_anchors)
            price_anchors = list(pb_pa)
            pe_q = [None] * 5
            price_b = list(pb_price_bounds)
            band_metric = "pb"
            band_source = pb_src
            target_period = "BVPS"
            if pb_src == "own_history":
                status = "ok_own_pb"
                valuation_method = "own_pb"
                peer_count = 0
                if reason_mode == "industry":
                    status_reason = f"{meta['industry']}屬淨值循環產業，採用自身近五年P/B估值"
                elif reason_mode == "cyclical":
                    status_reason = "景氣循環股盈餘處極端區間，改採自身近五年P/B估值"
                else:
                    status_reason = "EPS非正，改採自身近五年P/B估值"
            else:
                status = "ok_peer_pb"
                valuation_method = "peer_pb"
                peer_count = int(pb_peer_count)
                peer_label = (
                    meta["precise_group"]
                    if pb_src == "precise_group"
                    else (meta["industry"] or "同業")
                )
                if reason_mode == "industry":
                    status_reason = f"{meta['industry']}屬淨值循環產業，採用{peer_label}同業P/B估值"
                elif reason_mode == "cyclical":
                    status_reason = f"景氣循環或極低PE異常區間，改採{peer_label}同業P/B估值"
                else:
                    status_reason = f"EPS非正，改採{peer_label}同業P/B估值"
            if has_positive_eps and reason_mode in {"industry", "cyclical"}:
                pb_replaced_positive_pe = True

        if current_close is None:
            status = "no_price"
            status_reason = "缺少最新收盤價"
        elif pb_has_valid_band and (should_promote_industry_pb or is_cyclical_extreme or is_windfall_pe_trap):
            _promote_pb_primary("industry" if should_promote_industry_pb else "cyclical")
        elif has_positive_eps:
            anchors = robust_six_anchors(valid_pe)
            if anchors:
                status = "ok_own_pe"
                status_reason = "使用自身近五年有效月均PE"
                valuation_method = "own_pe"
                band_metric = "pe"
                band_source = "own_history"
            else:
                prec_res = _loo_peer_anchors(
                    precise_peers, pe_prec_cache, meta["precise_group"], sid, MIN_PRECISE_PEERS
                )
                if prec_res is not None:
                    anchors, used_peer_pe_pool, peer_count = prec_res
                    status = "ok_peer_pe"
                    status_reason = f"自身僅{months_covered}個有效月，改用精細族群前瞻PE"
                    valuation_method = "peer_pe"
                    band_metric = "pe"
                    band_source = "precise_group"
                else:
                    ind_res = _loo_peer_anchors(
                        industry_peers, pe_ind_cache, meta["industry"], sid, MIN_INDUSTRY_PEERS
                    )
                    if ind_res is not None:
                        anchors, used_peer_pe_pool, peer_count = ind_res
                        status = "ok_peer_pe"
                        status_reason = f"精細族群不足，改用{meta['industry'] or '原產業'}前瞻PE"
                        valuation_method = "peer_pe"
                        band_metric = "pe"
                        band_source = "industry"
            if anchors:
                pe_q = anchors[1:]
                raw_pa = [float(anchor) * float(forecast_eps) for anchor in anchors]
                if all(math.isfinite(x) for x in raw_pa):
                    price_anchors = [round(x, 2) for x in raw_pa]
                    price_b = price_anchors[1:]
                else:
                    anchors = None
                    pe_q = [None] * 5
                    price_b = [None] * 5
                    status = "no_eps"
                    status_reason = "估值基礎溢出，無法計算P/E價格帶"
                    valuation_method = ""
                    band_metric = ""
                    band_source = ""
                    peer_count = 0
                    used_peer_pe_pool = None
        else:
            if not shares:
                status = "no_shares"
                status_reason = "缺少MOPS普通股數，無法計算P/S價格帶"
            elif not revenue:
                status = "no_eps"
                status_reason = "EPS非正且缺少近12月營收"
            else:
                ps_prec_res = _loo_peer_anchors(
                    precise_ps, ps_prec_cache, meta["precise_group"], sid, MIN_PRECISE_PEERS
                )
                if ps_prec_res is not None:
                    anchors, _, peer_count = ps_prec_res
                    band_source = "precise_group"
                else:
                    ps_ind_res = _loo_peer_anchors(
                        industry_ps, ps_ind_cache, meta["industry"], sid, MIN_INDUSTRY_PEERS
                    )
                    if ps_ind_res is not None:
                        anchors, _, peer_count = ps_ind_res
                        band_source = "industry"
                if anchors:
                    status = "ok_peer_ps"
                    status_reason = "EPS非正，使用同業P/S與TTM營收替代估值"
                    valuation_method = "peer_ps"
                    band_metric = "ps"
                    raw_pa = [float(anchor) * float(revenue) / float(shares) for anchor in anchors]
                    if all(math.isfinite(x) for x in raw_pa):
                        price_anchors = [round(x, 2) for x in raw_pa]
                        price_b = price_anchors[1:]
                    else:
                        anchors = None
                        pe_q = [None] * 5
                        price_b = [None] * 5
                        status = "no_eps"
                        status_reason = "估值基礎溢出，無法計算P/S價格帶"
                        valuation_method = ""
                        band_metric = ""
                        band_source = ""
                        peer_count = 0
                else:
                    status = "insufficient_peers"
                    status_reason = "EPS非正且同業P/S樣本不足"

            # Rescue loss-making stocks with positive book value via P/B when P/S is unavailable.
            if not (anchors and price_anchors and valid_price_anchors(price_anchors)) and pb_has_valid_band:
                _promote_pb_primary("loss")

        if price_anchors and not valid_price_anchors(price_anchors):
            status = "no_eps" if band_metric == "ps" else "insufficient_peers"
            status_reason = "估值基礎過小，價格錨點無法形成有效遞增區間"
            anchors = None
            price_anchors = None
            pe_q = [None] * 5
            price_b = [None] * 5
            valuation_method = ""
            band_metric = ""
            band_source = ""
            peer_count = 0
            used_peer_pe_pool = None

        fair_price: float | None = None
        upside_to_fair_pct: float | None = None
        if valid_price_anchors(price_anchors) and len(price_b) == 5:
            tier = _tier_from_price(float(current_close), price_b)
            b2_f = _safe_finite_float(price_b[1])
            b3_f = _safe_finite_float(price_b[2])
            if b2_f is not None and b3_f is not None:
                fp_raw = b2_f / 2.0 + b3_f / 2.0
                if math.isfinite(fp_raw) and fp_raw > 0.0:
                    fair_price = round(fp_raw, 2)
                    if current_close is not None and float(current_close) > 0.0:
                        up_raw = (fair_price / float(current_close) - 1.0) * 100.0
                        if math.isfinite(up_raw):
                            upside_to_fair_pct = round(up_raw, 2)

            if (
                band_metric == "pe"
                and forecast_high_eps is not None
                and math.isfinite(float(forecast_high_eps))
                and float(forecast_high_eps) > 0
                and all(q is not None for q in pe_q)
            ):
                raw_cb = [float(q) * float(forecast_high_eps) for q in pe_q]  # type: ignore[arg-type]
                if all(math.isfinite(x) for x in raw_cb):
                    cycle_bounds = [round(x, 2) for x in raw_cb]
                    if all(b > 0.0 for b in cycle_bounds) and all(
                        cycle_bounds[idx] < cycle_bounds[idx + 1] for idx in range(4)
                    ):
                        cycle_tier = _tier_from_price(float(current_close), cycle_bounds)

            # Strict TTM-vs-TTM own pe_percentile (only when >= MIN_PE_MONTHS own history & TTM > 0).
            if (
                band_metric == "pe"
                and months_covered >= MIN_PE_MONTHS
                and current_close is not None
                and float(current_close) > 0.0
                and ttm is not None
                and math.isfinite(float(ttm))
                and float(ttm) > 0.0
            ):
                ttm_pe = float(current_close) / float(ttm)
                if math.isfinite(ttm_pe) and ttm_pe > 0.0:
                    pct_raw = _pe_percentile(ttm_pe, valid_pe[-60:])
                    if pct_raw is not None and math.isfinite(pct_raw):
                        pe_pct = round(pct_raw, 2)

            # Additive LOO peer forward-PE percentile.
            if (
                band_metric == "pe"
                and current_close is not None
                and float(current_close) > 0.0
                and forecast_eps is not None
                and math.isfinite(float(forecast_eps))
                and float(forecast_eps) > 0.0
            ):
                pool_for_pct = used_peer_pe_pool
                if pool_for_pct is None:
                    p_res = _loo_peer_anchors(
                        precise_peers, pe_prec_cache, meta["precise_group"], sid, MIN_PRECISE_PEERS
                    )
                    if p_res is None:
                        p_res = _loo_peer_anchors(
                            industry_peers, pe_ind_cache, meta["industry"], sid, MIN_INDUSTRY_PEERS
                        )
                    if p_res is not None:
                        pool_for_pct = p_res[1]
                if pool_for_pct:
                    fwd_pe = float(current_close) / float(forecast_eps)
                    if math.isfinite(fwd_pe) and fwd_pe > 0.0:
                        pp_raw = _pe_percentile(fwd_pe, pool_for_pct)
                        if pp_raw is not None and math.isfinite(pp_raw):
                            peer_pe_pct = round(pp_raw, 2)

        market_cap_billion: float | None = None
        if current_close is not None and float(current_close) > 0.0 and shares and float(shares) > 0.0:
            mc_raw = float(current_close) * float(shares) / 1e8  # Taiwan 億元
            if math.isfinite(mc_raw) and mc_raw > 0.0:
                market_cap_billion = round(mc_raw, 2)

        rev_yoy_clean: float | None = None
        raw_rev_yoy = _safe_finite_float(est.get("revenue_avg_yoy"))
        if raw_rev_yoy is not None:
            rev_yoy_clean = round(raw_rev_yoy, 2)

        has_consensus = bool(consensus is not None and int(consensus.get("source_count") or 0) > 0)
        has_catalyst = sid in cat_set

        est_risk_flags = set(est.get("risk_flags") or [])
        quality_flags: list[str] = []
        if valuation_method == "peer_pe":
            quality_flags.append("short_history_peer_fallback")
        if "earnings_deceleration" in est_risk_flags:
            quality_flags.append("earnings_deceleration")
        if band_metric == "pe" and "aggressive_run_rate_extrapolation" in est_risk_flags:
            quality_flags.append("aggressive_run_rate_extrapolation")
        if est.get("official_pe_eps_calibrated"):
            quality_flags.append("official_pe_eps_calibrated")
        if band_metric == "pb" and pb_replaced_positive_pe:
            quality_flags.append("cyclical_pb_primary")
        if sid in split_map:
            quality_flags.append("split_discontinuity_quarantined")
        if forecast_method == "analyst_consensus" and band_metric == "pe":
            cons_fwd_mismatch = (
                bool(consensus.get("forward_consensus_vs_ttm_multiple"))
                if isinstance(consensus, dict) and "forward_consensus_vs_ttm_multiple" in consensus
                else bool(isinstance(consensus, dict) and int(consensus.get("target_year") or 0) > as_of.year)
            )
            if cons_fwd_mismatch:
                quality_flags.append("forward_consensus_vs_ttm_multiple")
        if sid in cb_set:
            quality_flags.append("convertible_dilution_possible")

        if pb_implied_bps is not None and pb_ratio is not None:
            pb_reference = _sanitize_json_finite(
                {
                    "pb_ratio": round(float(pb_ratio), 4),
                    "implied_bps": pb_implied_bps,
                    "source": pb_src,
                    "peer_count": pb_peer_count,
                    "pb_anchors": pb_anchors or [],
                    "price_bounds": pb_price_bounds,
                    "pb_tier": pb_tier,
                    "fair_price": pb_fair_price,
                    "cross_sectional_only": bool(pb_src != "own_history"),
                    "is_pb_preferred": bool(
                        is_pb_preferred_industry
                        or est.get("is_cyclical")
                        or band_metric in {"ps", "pb"}
                    ),
                }
            )

        snap_rows.append(
            {
                "stock_id": sid,
                "as_of": str(as_of),
                "forecast_eps": forecast_eps,
                "forecast_method": forecast_method,
                "forecast_low_eps": forecast_low_eps,
                "forecast_high_eps": forecast_high_eps,
                "forecast_confidence": forecast_confidence,
                "forecast_signal_count": forecast_signal_count,
                "ttm_eps": ttm,
                "annual_eps_est": annual_eps,
                "pe_q1": pe_q[0],
                "pe_q2": pe_q[1],
                "pe_q3": pe_q[2],
                "pe_q4": pe_q[3],
                "pe_q5": pe_q[4],
                "price_b1": price_b[0],
                "price_b2": price_b[1],
                "price_b3": price_b[2],
                "price_b4": price_b[3],
                "price_b5": price_b[4],
                "current_close": current_close,
                "tier": tier,
                "cycle_tier": cycle_tier,
                "eps_grade": _eps_grade(annual_eps),
                "pe_percentile": pe_pct,
                "peer_pe_percentile": peer_pe_pct,
                "months_covered": months_covered,
                "status": status,
                "status_reason": status_reason,
                "valuation_method": valuation_method,
                "band_metric": band_metric,
                "target_period": target_period,
                "band_source": band_source,
                "anchor_values_json": json.dumps(anchors, ensure_ascii=False, allow_nan=False) if anchors else None,
                "price_anchors_json": json.dumps(price_anchors, ensure_ascii=False, allow_nan=False) if price_anchors else None,
                "peer_count": peer_count,
                "fair_price": fair_price,
                "upside_to_fair_pct": upside_to_fair_pct,
                "current_ps": current_ps,
                "pb_ratio": round(float(pb_ratio), 4) if pb_ratio is not None else None,
                "dividend_yield": round(float(dividend_yield), 4) if dividend_yield is not None else None,
                "official_pe": round(float(official_pe), 4) if official_pe is not None else None,
                "market_cap_billion": market_cap_billion,
                "revenue_avg_yoy": rev_yoy_clean,
                "latest_eps_quarter": est.get("latest_eps_quarter"),
                "eps_quarters_count": int(est.get("eps_quarters_count") or 0),
                "eps_source": est.get("eps_source"),
                "has_consensus": 1 if has_consensus else 0,
                "has_catalyst": 1 if has_catalyst else 0,
                "quality_flags_json": json.dumps(quality_flags, ensure_ascii=False, allow_nan=False),
                "pb_reference_json": (
                    json.dumps(pb_reference, ensure_ascii=False, allow_nan=False)
                    if pb_reference is not None
                    else None
                ),
                "updated_at": ts_now,
            }
        )
    return snap_rows


def _compute_monthly_pe_pit_in_memory(
    db: Session,
    as_of: date,
    eps_all_rows: list[Any],
    *,
    years: int = 5,
    has_kline_volume: bool = True,
    stock_ids: list[str] | None = None,
    split_cutoff_by_sid: dict[str, str] | None = None,
) -> dict[str, list[float]]:
    """Read-only in-memory PIT monthly P/E fallback when monthly_pe lacks coverage < as_of_ym."""
    if not eps_all_rows:
        return {}
    if stock_ids is not None and not stock_ids:
        return {}
    as_of_ym = as_of.strftime("%Y-%m")
    try:
        start = as_of - timedelta(days=365 * years + 60)
    except OverflowError:
        start = date.min

    kline_filter = _kline_ohlcv_filter_sql(db, require_volume=has_kline_volume)
    if stock_ids is not None:
        scoped_ids = list(dict.fromkeys(str(s) for s in stock_ids if s))
        if not scoped_ids:
            return {}
        target_set: set[str] | None = set(scoped_ids)
        stmt = text(
            f"""
            SELECT stock_id, substr(date, 1, 7) AS ym, AVG(close) AS close_avg
            FROM kline_technical
            WHERE stock_id IN :sids
              AND date >= :sd AND substr(date, 1, 7) < :as_of_ym
              AND {kline_filter}
            GROUP BY stock_id, substr(date, 1, 7)
            ORDER BY stock_id, ym
            """
        ).bindparams(bindparam("sids", expanding=True))
        k_rows: list[Any] = []
        for i in range(0, len(scoped_ids), 500):
            k_rows.extend(
                db.execute(
                    stmt,
                    {"sids": scoped_ids[i : i + 500], "sd": start.isoformat(), "as_of_ym": as_of_ym},
                ).fetchall()
            )
    else:
        target_set = None
        k_rows = db.execute(
            text(
                f"""
                SELECT stock_id, substr(date, 1, 7) AS ym, AVG(close) AS close_avg
                FROM kline_technical
                WHERE date >= :sd AND substr(date, 1, 7) < :as_of_ym
                  AND {kline_filter}
                GROUP BY stock_id, substr(date, 1, 7)
                ORDER BY stock_id, ym
                """
            ),
            {"sd": start.isoformat(), "as_of_ym": as_of_ym},
        ).fetchall()
    if not k_rows:
        return {}

    monthly_by_sid: dict[str, list[tuple[str, float]]] = {}
    for sid_raw, ym_raw, avg_raw in k_rows:
        if not sid_raw or not ym_raw or avg_raw is None:
            continue
        avg_val = _safe_finite_float(avg_raw)
        if avg_val is None or avg_val <= 0:
            continue
        monthly_by_sid.setdefault(str(sid_raw), []).append((str(ym_raw), avg_val))
    if not monthly_by_sid:
        return {}

    eps_by_sid: dict[str, list[tuple[date, int, date, float]]] = {}
    for row in eps_all_rows:
        if not row or not row[0] or not row[1] or row[2] is None:
            continue
        src_raw = row[6] if len(row) > 6 else None
        if _is_pe_implied_source(src_raw):
            continue
        sid_str = str(row[0])
        if target_set is not None and sid_str not in target_set:
            continue
        try:
            eps_val = float(row[2])
            if not math.isfinite(eps_val):
                continue
            q_date = _to_date(row[1])
        except (TypeError, ValueError):
            continue
        y_raw = row[4] if len(row) > 4 else None
        q_raw = row[5] if len(row) > 5 else None
        key = _resolve_quarter_key(q_date, y_raw, q_raw)
        if key is None:
            continue
        y_int, q_int = key
        try:
            avail_after = max(q_date, _quarter_available_after(y_int, q_int))
        except (TypeError, ValueError, OverflowError):
            continue
        eps_by_sid.setdefault(sid_str, []).append(
            (avail_after, _quarter_index(y_int, q_int), q_date, eps_val)
        )
    for entries in eps_by_sid.values():
        entries.sort(key=lambda item: (item[0], item[2]))

    split_map = split_cutoff_by_sid or {}
    pe_by_sid: dict[str, list[float]] = {}
    month_end_cache: dict[str, date] = {}
    for sid, month_list in monthly_by_sid.items():
        q_entries = eps_by_sid.get(sid)
        if not q_entries:
            continue
        q_len = len(q_entries)
        q_ptr = 0
        avail_q_map: dict[int, float] = {}
        avail_q_date: dict[int, date] = {}
        valid_pes: list[float] = []
        split_cutoff_ym = split_map.get(sid)
        for ym, close_avg in month_list:
            month_end = month_end_cache.get(ym)
            if month_end is None:
                try:
                    month_end = _month_end_date(ym)
                except (TypeError, ValueError, OverflowError):
                    continue
                month_end_cache[ym] = month_end
            while q_ptr < q_len and q_entries[q_ptr][0] <= month_end:
                _, q_idx, q_d, eps_v = q_entries[q_ptr]
                prev_d = avail_q_date.get(q_idx)
                if prev_d is None or q_d >= prev_d:
                    avail_q_date[q_idx] = q_d
                    avail_q_map[q_idx] = eps_v
                q_ptr += 1
            if split_cutoff_ym is not None and ym <= split_cutoff_ym:
                continue
            ttm = _contiguous_ttm_eps(avail_q_map, month_end) if avail_q_map else None
            if ttm is not None and ttm > 0:
                pe = close_avg / ttm
                if math.isfinite(pe) and 0 < pe < 200:
                    valid_pes.append(float(pe))
        if valid_pes:
            pe_by_sid[sid] = valid_pes[-60:]
    return pe_by_sid


def _parse_json_float_list(raw: Any) -> list[float]:
    if not raw:
        return []
    try:
        parsed = json.loads(str(raw))
        if not isinstance(parsed, list):
            return []
        clean: list[float] = []
        for x in parsed:
            val = _safe_finite_float(x)
            if val is not None:
                clean.append(val)
        return clean
    except (TypeError, ValueError, json.JSONDecodeError):
        return []


def _parse_json_str_list(raw: Any) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    try:
        parsed = json.loads(str(raw))
        if not isinstance(parsed, list):
            return []
        return [str(x).strip() for x in parsed if str(x).strip()]
    except (TypeError, ValueError, json.JSONDecodeError):
        return []


def _parse_json_dict(raw: Any) -> dict[str, Any] | None:
    if not raw:
        return None
    if isinstance(raw, dict):
        return _sanitize_json_finite(raw)
    try:
        parsed = json.loads(str(raw))
        if isinstance(parsed, dict):
            return _sanitize_json_finite(parsed)
        return None
    except (TypeError, ValueError, json.JSONDecodeError):
        return None


def _hydrate_snapshot_derived_fields(snap: dict[str, Any]) -> dict[str, Any]:
    """Ensure all 16 V-ACC-08 additive fields and non-PE (PS/PB) current_pe guard are normalized on a snapshot dict."""
    band_metric = str(snap.get("band_metric") or "")
    status = str(snap.get("status") or "")
    is_non_pe = band_metric in {"ps", "pb"} or status in {"ok_peer_ps", "ok_own_pb", "ok_peer_pb"}

    close_f = _safe_finite_float(snap.get("current_close"))
    if is_non_pe:
        snap["current_pe"] = None
    else:
        eps = _safe_finite_float(snap.get("annual_eps_est"))
        if eps is None:
            eps = _safe_finite_float(snap.get("forecast_eps"))
        raw_pe = (
            (close_f / eps)
            if (close_f is not None and close_f > 0.0 and eps is not None and eps > 0.0)
            else None
        )
        snap["current_pe"] = raw_pe if (raw_pe is not None and math.isfinite(raw_pe)) else None

    fp = _safe_finite_float(snap.get("fair_price"))
    if fp is None:
        b2 = _safe_finite_float(snap.get("price_b2"))
        b3 = _safe_finite_float(snap.get("price_b3"))
        if b2 is not None and b3 is not None:
            raw_fp = b2 / 2.0 + b3 / 2.0
            if math.isfinite(raw_fp) and raw_fp > 0.0:
                fp = round(raw_fp, 2)
    snap["fair_price"] = fp

    up = _safe_finite_float(snap.get("upside_to_fair_pct"))
    if up is None and fp is not None and close_f is not None and close_f > 0.0:
        raw_up = (fp / close_f - 1.0) * 100.0
        if math.isfinite(raw_up):
            up = round(raw_up, 2)
    snap["upside_to_fair_pct"] = up

    for num_key in (
        "current_ps",
        "peer_pe_percentile",
        "pb_ratio",
        "dividend_yield",
        "official_pe",
        "market_cap_billion",
        "revenue_avg_yoy",
    ):
        snap[num_key] = _safe_finite_float(snap.get(num_key))

    snap["latest_eps_quarter"] = str(snap["latest_eps_quarter"]).strip() if snap.get("latest_eps_quarter") else None
    snap["eps_quarters_count"] = int(snap.get("eps_quarters_count") or 0)
    snap["eps_source"] = str(snap["eps_source"]).strip() if snap.get("eps_source") else None
    snap["has_consensus"] = bool(snap.get("has_consensus"))
    snap["has_catalyst"] = bool(snap.get("has_catalyst"))

    if "quality_flags" in snap and isinstance(snap["quality_flags"], list):
        snap["quality_flags"] = _parse_json_str_list(snap["quality_flags"])
    else:
        snap["quality_flags"] = _parse_json_str_list(snap.get("quality_flags_json"))

    if "pb_reference" in snap and isinstance(snap["pb_reference"], dict):
        snap["pb_reference"] = _sanitize_json_finite(snap["pb_reference"])
    else:
        snap["pb_reference"] = _parse_json_dict(snap.get("pb_reference_json"))

    return snap


def evaluate_valuation_pit(
    db: Session,
    as_of: date | datetime | str,
    stock_ids: list[str] | None = None,
    group_map: dict[str, str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Compute point-in-time valuations strictly in memory with ZERO SQLite writes or DDL.

    Enforces:
      - monthly_pe.ym < as_of.strftime('%Y-%m') (or in-memory PIT monthly P/E fallback)
      - >35% raw K-line split quarantine strictly <= as_of
      - daily_market_valuation.date <= as_of (optional / fail-soft)
      - stock_capital_snapshot.date <= as_of
      - monthly_revenue statutory filing lag + 12M contiguity + bounded-span 3M YoY
      - quarterly_eps statutory filing lag + strict 4Q contiguous TTM + pe_implied exclusion
      - approved_consensus_map(db, as_of) bounded to [as_of - 180d, as_of]
      - peer pools constructed across the full available universe before filtering stock_ids
    """
    as_of_d = _to_date(as_of)
    as_of_iso = as_of_d.isoformat()
    as_of_ym = as_of_d.strftime("%Y-%m")

    kline_cols = _table_columns(db, "kline_technical")
    has_vol = "volume" in kline_cols
    ohlc_cols = tuple(c for c in ("open", "high", "low") if c in kline_cols)
    close_map: dict[str, float] = {}
    if kline_cols:
        vol_clause = (
            "AND volume IS NOT NULL AND typeof(volume) IN ('integer', 'real') AND volume > 0 AND volume < 9e999"
            if has_vol
            else ""
        )
        k_vol_clause = (
            "AND k.volume IS NOT NULL AND typeof(k.volume) IN ('integer', 'real') AND k.volume > 0 AND k.volume < 9e999"
            if has_vol
            else ""
        )
        ohlc_clause = " ".join(
            f"AND {c} IS NOT NULL AND typeof({c}) IN ('integer', 'real') AND {c} > 0 AND {c} < 9e999"
            for c in ohlc_cols
        )
        k_ohlc_clause = " ".join(
            f"AND k.{c} IS NOT NULL AND typeof(k.{c}) IN ('integer', 'real') AND k.{c} > 0 AND k.{c} < 9e999"
            for c in ohlc_cols
        )
        close_rows = db.execute(
            text(
                f"""
                SELECT k.stock_id, k.close
                FROM kline_technical k
                JOIN (
                  SELECT stock_id, MAX(date) AS max_date
                  FROM kline_technical
                  WHERE date <= :d
                    AND close IS NOT NULL AND typeof(close) IN ('integer', 'real') AND close > 0 AND close < 9e999
                    {vol_clause} {ohlc_clause}
                  GROUP BY stock_id
                ) latest ON latest.stock_id = k.stock_id AND latest.max_date = k.date
                WHERE k.close IS NOT NULL AND typeof(k.close) IN ('integer', 'real') AND k.close > 0 AND k.close < 9e999
                  {k_vol_clause} {k_ohlc_clause}
                """
            ),
            {"d": as_of_iso},
        ).fetchall()
        for r in close_rows:
            if not r or not r[0] or r[1] is None:
                continue
            c_val = _finite_float(r[1])
            if c_val is not None and c_val > 0.0:
                close_map[str(r[0])] = c_val

    theme_groups: dict[str, str] = {}
    theme_industries: dict[str, str] = {}
    if group_map is not None:
        theme_source = "injected_group_map"
        theme_groups = {str(k): str(v or "").strip() for k, v in group_map.items()}
    else:
        theme_cols = _table_columns(db, "stock_theme_cache")
        if theme_cols:
            theme_source = "stock_theme_cache"
            ind_expr = "industry" if "industry" in theme_cols else "NULL"
            t_rows = db.execute(
                text(f"SELECT stock_id, precise_group, {ind_expr} FROM stock_theme_cache")
            ).fetchall()
            for r in t_rows:
                if r and r[0]:
                    sid = str(r[0])
                    theme_groups[sid] = str(r[1] or "").strip()
                    if r[2] and str(r[2]).strip():
                        theme_industries[sid] = str(r[2]).strip()
        else:
            theme_source = "none"

    stock_meta: dict[str, dict[str, str]] = {}
    if _table_columns(db, "stock_basic"):
        s_rows = db.execute(text("SELECT stock_id, name, industry FROM stock_basic")).fetchall()
        for r in s_rows:
            if r and r[0]:
                sid = str(r[0])
                raw_ind = theme_industries.get(sid) or str(r[2] or "")
                stock_meta[sid] = {
                    "name": str(r[1] or ""),
                    "industry": normalize_industry(raw_ind),
                    "precise_group": theme_groups.get(sid, ""),
                }

    eps_cols = _table_columns(db, "quarterly_eps")
    eps_all_rows: list[Any] = []
    eps_by_sid: dict[str, pd.DataFrame] = {}
    if eps_cols:
        diluted_expr = "eps_diluted" if "eps_diluted" in eps_cols else "NULL"
        year_expr = "year" if "year" in eps_cols else "NULL"
        quarter_expr = "quarter" if "quarter" in eps_cols else "NULL"
        source_expr = "source" if "source" in eps_cols else "NULL"
        source_filter = "AND LOWER(COALESCE(source, '')) <> 'pe_implied'" if "source" in eps_cols else ""
        eps_all_rows = db.execute(
            text(
                f"""
                SELECT stock_id, date, eps_basic, {diluted_expr}, {year_expr}, {quarter_expr}, {source_expr}
                FROM quarterly_eps
                WHERE date <= :d AND eps_basic IS NOT NULL {source_filter}
                ORDER BY stock_id, date
                """
            ),
            {"d": as_of_iso},
        ).fetchall()
        if eps_all_rows:
            eps_all_df = pd.DataFrame(
                eps_all_rows,
                columns=["stock_id", "date", "eps_basic", "eps_diluted", "year", "quarter", "source"],
            )
            eps_all_df["stock_id"] = eps_all_df["stock_id"].astype(str)
            eps_all_df["date"] = pd.to_datetime(eps_all_df["date"], errors="coerce")
            eps_all_df["eps"] = pd.to_numeric(eps_all_df["eps_basic"], errors="coerce")
            eps_all_df = eps_all_df.dropna(subset=["date", "eps"])
            eps_all_df = eps_all_df[np.isfinite(eps_all_df["eps"].to_numpy(dtype=np.float64))]
            eps_all_df = eps_all_df[~eps_all_df["source"].apply(_is_pe_implied_source)]
            if not eps_all_df.empty:
                dates_col = eps_all_df["date"].tolist()
                years_col = eps_all_df["year"].tolist()
                quarters_col = eps_all_df["quarter"].tolist()
                keep_mask_pit: list[bool] = []
                avail_after_list: list[date] = []
                for d_ts, y_val, q_val in zip(dates_col, years_col, quarters_col):
                    q_d = d_ts.date()
                    key = _resolve_quarter_key(
                        q_d,
                        None if pd.isna(y_val) else y_val,
                        None if pd.isna(q_val) else q_val,
                    )
                    if key is None:
                        keep_mask_pit.append(False)
                        continue
                    try:
                        avail_after_list.append(max(q_d, _quarter_available_after(key[0], key[1])))
                        keep_mask_pit.append(True)
                    except (TypeError, ValueError, OverflowError):
                        keep_mask_pit.append(False)
                if avail_after_list:
                    eps_all_df = eps_all_df.loc[keep_mask_pit].copy()
                    eps_all_df["avail_after"] = avail_after_list
                    for sid_key, grp in eps_all_df.groupby("stock_id", sort=False):
                        eps_by_sid[str(sid_key)] = grp

    split_cutoff_by_sid = (
        _detect_split_quarantine_cutoff_ym(db, as_of_d, years=5, has_kline_volume=has_vol)
        if kline_cols
        else {}
    )

    pe_by_sid: dict[str, list[float]] = {}
    if _table_columns(db, "monthly_pe"):
        pe_rows = db.execute(
            text(
                """
                SELECT stock_id, ym, pe
                FROM monthly_pe
                WHERE ym < :as_of_ym
                  AND pe IS NOT NULL AND pe > 0 AND pe < 200
                ORDER BY stock_id, ym
                """
            ),
            {"as_of_ym": as_of_ym},
        ).fetchall()
        if pe_rows:
            pe_df = pd.DataFrame(pe_rows, columns=["stock_id", "ym", "pe"])
            pe_df["stock_id"] = pe_df["stock_id"].astype(str)
            pe_df["ym"] = pe_df["ym"].astype(str)
            pe_df["pe"] = pd.to_numeric(pe_df["pe"], errors="coerce")
            pe_df = pe_df.dropna(subset=["pe"])
            pe_df = pe_df[(pe_df["pe"] > 0) & (pe_df["pe"] < 200)].sort_values(["stock_id", "ym"])
            for sid_key, grp in pe_df.groupby("stock_id", sort=False):
                sid_s = str(sid_key)
                cutoff_ym = split_cutoff_by_sid.get(sid_s)
                if cutoff_ym is not None:
                    grp = grp[grp["ym"] > cutoff_ym]
                vals = [float(x) for x in grp["pe"].tail(60).tolist() if math.isfinite(float(x))]
                if vals:
                    pe_by_sid[sid_s] = vals
    if kline_cols and eps_all_rows:
        if not pe_by_sid:
            pe_by_sid = _compute_monthly_pe_pit_in_memory(
                db,
                as_of_d,
                eps_all_rows,
                years=5,
                has_kline_volume=has_vol,
                split_cutoff_by_sid=split_cutoff_by_sid,
            )
        else:
            universe_for_pe = set(close_map) | set(stock_meta)
            underfilled_sids = sorted(
                sid
                for sid in universe_for_pe
                if len(pe_by_sid.get(sid, [])) < MIN_PE_MONTHS and sid in eps_by_sid
            )
            if underfilled_sids:
                fallback_pe = _compute_monthly_pe_pit_in_memory(
                    db,
                    as_of_d,
                    eps_all_rows,
                    years=5,
                    has_kline_volume=has_vol,
                    stock_ids=underfilled_sids if len(underfilled_sids) <= 500 else None,
                    split_cutoff_by_sid=split_cutoff_by_sid,
                )
                for sid, vals in fallback_pe.items():
                    existing = pe_by_sid.get(sid, [])
                    if len(existing) < MIN_PE_MONTHS and len(vals) > len(existing):
                        pe_by_sid[sid] = vals

    revenue_map: dict[str, float] = {}
    rev_yoys_by_sid: dict[str, list[float]] = {}
    rev_cols = _table_columns(db, "monthly_revenue")
    if rev_cols:
        rev_expr = "revenue" if "revenue" in rev_cols else "NULL"
        ry_expr = "revenue_year" if "revenue_year" in rev_cols else "NULL"
        rm_expr = "revenue_month" if "revenue_month" in rev_cols else "NULL"
        yoy_expr = "yoy_pct" if "yoy_pct" in rev_cols else "NULL"
        rev_rows = db.execute(
            text(
                f"""
                SELECT stock_id, date, {rev_expr}, {ry_expr}, {rm_expr}, {yoy_expr}
                FROM monthly_revenue
                WHERE date <= :d
                ORDER BY stock_id, date DESC
                """
            ),
            {"d": as_of_iso},
        ).fetchall()
        entries_by_sid: dict[str, list[tuple[date, int, int, Any, Any]]] = {}
        for r in rev_rows:
            if not r or not r[0] or r[1] is None:
                continue
            sid = str(r[0])
            try:
                d_obj = _to_date(r[1])
            except (TypeError, ValueError):
                continue
            ym_resolved = _resolve_revenue_ym(d_obj, r[3], r[4])
            if ym_resolved is None:
                continue
            y_int, m_int = ym_resolved
            entries_by_sid.setdefault(sid, []).append((d_obj, y_int, m_int, r[2], r[5]))

        for sid, entries in entries_by_sid.items():
            ttm_rev, yoys_3m = _extract_revenue_signals(entries, as_of_d)
            if ttm_rev is not None:
                revenue_map[sid] = ttm_rev
            if yoys_3m:
                rev_yoys_by_sid[sid] = yoys_3m

    capital_map: dict[str, float] = {}
    if _table_columns(db, "stock_capital_snapshot"):
        cap_rows = db.execute(
            text(
                """
                SELECT c.stock_id, c.issued_common_shares, c.diluted_shares
                FROM stock_capital_snapshot c
                JOIN (
                  SELECT stock_id, MAX(date) AS max_date
                  FROM stock_capital_snapshot
                  WHERE date <= :d
                    AND (
                      (typeof(diluted_shares) IN ('integer', 'real') AND diluted_shares > 0 AND diluted_shares < 9e999)
                      OR (typeof(issued_common_shares) IN ('integer', 'real') AND issued_common_shares > 0 AND issued_common_shares < 9e999)
                    )
                  GROUP BY stock_id
                ) latest ON latest.stock_id = c.stock_id AND latest.max_date = c.date
                """
            ),
            {"d": as_of_iso},
        ).fetchall()
        for r in cap_rows:
            if not r or not r[0]:
                continue
            chosen = _safe_finite_float(r[2])
            if chosen is None or chosen <= 0.0:
                chosen = _safe_finite_float(r[1])
            if chosen is not None and chosen > 0.0:
                capital_map[str(r[0])] = chosen

    consensus_by_sid: dict[str, dict[str, Any]] = {}
    if _table_columns(db, "forward_eps_estimate"):
        try:
            consensus_by_sid = approved_consensus_map(db, as_of_d)
        except Exception:
            consensus_by_sid = {}

    market_val_map, pb_hist_by_sid = _load_daily_market_valuation_and_pb_history(
        db, as_of_d, pit_strict=True
    )
    catalyst_sids = (
        approved_catalyst_stock_ids(db, as_of=as_of_d)
        if _table_columns(db, "catalyst_scenario")
        else set()
    )
    cb_dilution_sids = (
        set(convertible_dilution_map(db, as_of=as_of_d).keys())
        if _table_columns(db, "convertible_bond_snapshot")
        else set()
    )

    requested_set = (
        {str(s).strip() for s in stock_ids if str(s).strip()}
        if stock_ids is not None
        else None
    )
    all_sids = {
        sid
        for sid in (set(pe_by_sid) | set(close_map) | set(stock_meta))
        if _is_equity_valuation_stock_id(sid)
    }
    if requested_set is not None:
        all_sids |= requested_set
    for sid in all_sids:
        if sid not in stock_meta and (sid in theme_groups or sid in theme_industries):
            stock_meta[sid] = {
                "name": "",
                "industry": normalize_industry(theme_industries.get(sid, "")),
                "precise_group": theme_groups.get(sid, ""),
            }

    records = _compute_valuation_records(
        all_sids=all_sids,
        as_of=as_of_d,
        close_map=close_map,
        stock_meta=stock_meta,
        pe_by_sid=pe_by_sid,
        eps_by_sid=eps_by_sid,
        rev_yoys_by_sid=rev_yoys_by_sid,
        revenue_map=revenue_map,
        capital_map=capital_map,
        consensus_by_sid=consensus_by_sid,
        now_s=as_of_iso,
        market_val_map=market_val_map,
        pb_hist_by_sid=pb_hist_by_sid,
        catalyst_sids=catalyst_sids,
        cb_dilution_sids=cb_dilution_sids,
        split_cutoff_by_sid=split_cutoff_by_sid,
    )

    out: dict[str, dict[str, Any]] = {}
    for row in records:
        sid = str(row["stock_id"])
        if requested_set is not None and sid not in requested_set:
            continue
        hydrated = _hydrate_snapshot_derived_fields(dict(row))
        close = _safe_finite_float(hydrated.get("current_close"))
        feps = _safe_finite_float(hydrated.get("forecast_eps"))
        is_non_pe = (
            hydrated.get("band_metric") in {"ps", "pb"}
            or hydrated.get("status") in {"ok_peer_ps", "ok_own_pb", "ok_peer_pb"}
        )
        if is_non_pe:
            forward_pe = None
        else:
            raw_fpe = (
                close / feps
                if close is not None and close > 0.0 and feps is not None and feps > 0.0
                else None
            )
            forward_pe = raw_fpe if (raw_fpe is not None and math.isfinite(raw_fpe)) else None
        anchor_values = _parse_json_float_list(hydrated.get("anchor_values_json"))
        anchor_prices = _parse_json_float_list(hydrated.get("price_anchors_json"))
        enriched = _sanitize_json_finite(
            {
                **hydrated,
                "valuation_tier": hydrated["tier"],
                "tier_rank": TIER_RANK.get(str(hydrated["tier"] or ""), None),
                "forward_eps": feps,
                "current_price": close,
                "forward_pe": forward_pe,
                "current_pe": forward_pe,
                "anchor_values": anchor_values,
                "anchor_prices": anchor_prices,
                "price_anchors": anchor_prices,
                "theme_source": theme_source,
            }
        )
        out[sid] = enriched
    return out


def rebuild_valuation_snapshot(db: Session, as_of: date | None = None) -> dict[str, Any]:
    ensure_valuation_tables(db)
    _ensure_theme_cache_table(db)
    today_tw = taipei_today()
    as_of_d = (
        _to_date(as_of)
        if as_of is not None
        else (_latest_valid_kline_date(db, up_to=today_tw) or today_tw)
    )
    as_of_iso = as_of_d.isoformat()
    as_of_ym = as_of_d.strftime("%Y-%m")
    sync_curated_valuation_inputs(db)

    pe_rows = db.execute(
        text(
            """
            SELECT stock_id, ym, pe
            FROM monthly_pe
            WHERE ym <= :as_of_ym
              AND pe IS NOT NULL AND pe > 0 AND pe < 200
            ORDER BY stock_id, ym
            """
        ),
        {"as_of_ym": as_of_ym},
    ).fetchall()
    pe_df = pd.DataFrame(pe_rows, columns=["stock_id", "ym", "pe"])
    if pe_df.empty:
        build_monthly_pe(db, years=5, as_of=as_of_d)
        pe_rows = db.execute(
            text(
                """
                SELECT stock_id, ym, pe FROM monthly_pe
                WHERE ym <= :as_of_ym
                  AND pe IS NOT NULL AND pe > 0 AND pe < 200
                ORDER BY stock_id, ym
                """
            ),
            {"as_of_ym": as_of_ym},
        ).fetchall()
        pe_df = pd.DataFrame(pe_rows, columns=["stock_id", "ym", "pe"])

    split_cutoff_by_sid = _detect_split_quarantine_cutoff_ym(
        db, as_of_d, years=5, has_kline_volume=True
    )

    kline_filter_inner = _kline_ohlcv_filter_sql(db, require_volume=True)
    kline_filter_outer = _kline_ohlcv_filter_sql(db, alias="k", require_volume=True)
    close_rows = db.execute(
        text(
            f"""
            SELECT k.stock_id, k.close
            FROM kline_technical k
            JOIN (
              SELECT stock_id, MAX(date) AS max_date
              FROM kline_technical
              WHERE date<=:d AND {kline_filter_inner}
              GROUP BY stock_id
            ) latest ON latest.stock_id=k.stock_id AND latest.max_date=k.date
            WHERE {kline_filter_outer}
            """
        ),
        {"d": as_of_iso},
    ).fetchall()
    close_map: dict[str, float] = {}
    for r in close_rows:
        if not r or not r[0]:
            continue
        c_val = _safe_finite_float(r[1])
        if c_val is not None and c_val > 0.0:
            close_map[str(r[0])] = c_val

    stock_rows = db.execute(
        text(
            """
            SELECT s.stock_id, s.name,
                   COALESCE(NULLIF(TRIM(t.industry), ''), s.industry),
                   COALESCE(t.precise_group, '')
            FROM stock_basic s LEFT JOIN stock_theme_cache t ON t.stock_id=s.stock_id
            """
        )
    ).fetchall()
    stock_meta = {
        str(r[0]): {
            "name": str(r[1] or ""),
            "industry": normalize_industry(str(r[2] or "")),
            "precise_group": str(r[3] or "").strip(),
        }
        for r in stock_rows
        if r and r[0]
    }

    revenue_map: dict[str, float] = {}
    rev_yoys_by_sid: dict[str, list[float]] = {}
    rev_cols = _table_columns(db, "monthly_revenue")
    if rev_cols:
        rev_expr = "revenue" if "revenue" in rev_cols else "NULL"
        ry_expr = "revenue_year" if "revenue_year" in rev_cols else "NULL"
        rm_expr = "revenue_month" if "revenue_month" in rev_cols else "NULL"
        yoy_expr = "yoy_pct" if "yoy_pct" in rev_cols else "NULL"
        rev_rows = db.execute(
            text(
                f"""
                SELECT stock_id, date, {rev_expr}, {ry_expr}, {rm_expr}, {yoy_expr}
                FROM monthly_revenue
                WHERE date <= :d
                ORDER BY stock_id, date DESC
                """
            ),
            {"d": as_of_iso},
        ).fetchall()
        rev_entries_by_sid: dict[str, list[tuple[date, int, int, Any, Any]]] = {}
        for r in rev_rows:
            if not r or not r[0] or r[1] is None:
                continue
            try:
                d_obj = _to_date(r[1])
            except (TypeError, ValueError):
                continue
            ym_resolved = _resolve_revenue_ym(d_obj, r[3], r[4])
            if ym_resolved is None:
                continue
            y_int, m_int = ym_resolved
            rev_entries_by_sid.setdefault(str(r[0]), []).append((d_obj, y_int, m_int, r[2], r[5]))
        for sid, entries in rev_entries_by_sid.items():
            ttm_rev, yoys_3m = _extract_revenue_signals(entries, as_of_d)
            if ttm_rev is not None:
                revenue_map[sid] = ttm_rev
            if yoys_3m:
                rev_yoys_by_sid[sid] = yoys_3m

    capital_rows = db.execute(
        text(
            """
            SELECT c.stock_id, c.issued_common_shares, c.diluted_shares
            FROM stock_capital_snapshot c
            JOIN (
              SELECT stock_id, MAX(date) AS max_date
              FROM stock_capital_snapshot
              WHERE date <= :d
                AND (
                  (typeof(diluted_shares) IN ('integer', 'real') AND diluted_shares > 0 AND diluted_shares < 9e999)
                  OR (typeof(issued_common_shares) IN ('integer', 'real') AND issued_common_shares > 0 AND issued_common_shares < 9e999)
                )
              GROUP BY stock_id
            ) latest ON latest.stock_id=c.stock_id AND latest.max_date=c.date
            """
        ),
        {"d": as_of_iso},
    ).fetchall()
    capital_map: dict[str, float] = {}
    for r in capital_rows:
        if not r or not r[0]:
            continue
        cap_val = _safe_finite_float(r[2])
        if cap_val is None or cap_val <= 0.0:
            cap_val = _safe_finite_float(r[1])
        if cap_val is not None and cap_val > 0.0:
            capital_map[str(r[0])] = cap_val

    pe_by_sid: dict[str, list[float]] = {}
    if not pe_df.empty:
        pe_df = pe_df.copy()
        pe_df["stock_id"] = pe_df["stock_id"].astype(str)
        pe_df["ym"] = pe_df["ym"].astype(str)
        pe_df["pe"] = pd.to_numeric(pe_df["pe"], errors="coerce")
        pe_df = pe_df.dropna(subset=["pe"])
        pe_df = pe_df[(pe_df["pe"] > 0) & (pe_df["pe"] < 200)].sort_values(["stock_id", "ym"])
        for sid_key, grp in pe_df.groupby("stock_id", sort=False):
            sid_s = str(sid_key)
            cutoff_ym = split_cutoff_by_sid.get(sid_s)
            if cutoff_ym is not None:
                grp = grp[grp["ym"] > cutoff_ym]
            vals = [float(x) for x in grp["pe"].tail(60).tolist() if math.isfinite(float(x))]
            if vals:
                pe_by_sid[sid_s] = vals

    eps_cols = _table_columns(db, "quarterly_eps")
    eps_by_sid: dict[str, pd.DataFrame] = {}
    if eps_cols:
        diluted_expr = "eps_diluted" if "eps_diluted" in eps_cols else "NULL"
        year_expr = "year" if "year" in eps_cols else "NULL"
        quarter_expr = "quarter" if "quarter" in eps_cols else "NULL"
        source_expr = "source" if "source" in eps_cols else "NULL"
        source_filter = "AND LOWER(COALESCE(source, '')) <> 'pe_implied'" if "source" in eps_cols else ""
        eps_all_rows = db.execute(
            text(
                f"""
                SELECT stock_id, date, eps_basic, {diluted_expr}, {year_expr}, {quarter_expr}, {source_expr}
                FROM quarterly_eps
                WHERE date <= :d AND eps_basic IS NOT NULL {source_filter}
                ORDER BY stock_id, date
                """
            ),
            {"d": as_of_iso},
        ).fetchall()
        if eps_all_rows:
            eps_all_df = pd.DataFrame(
                eps_all_rows,
                columns=["stock_id", "date", "eps_basic", "eps_diluted", "year", "quarter", "source"],
            )
            eps_all_df["stock_id"] = eps_all_df["stock_id"].astype(str)
            eps_all_df["date"] = pd.to_datetime(eps_all_df["date"], errors="coerce")
            eps_all_df["eps"] = pd.to_numeric(eps_all_df["eps_basic"], errors="coerce")
            eps_all_df = eps_all_df.dropna(subset=["date", "eps"])
            eps_all_df = eps_all_df[np.isfinite(eps_all_df["eps"].to_numpy(dtype=np.float64))]
            eps_all_df = eps_all_df[~eps_all_df["source"].apply(_is_pe_implied_source)]
            if not eps_all_df.empty:
                dates_col = eps_all_df["date"].tolist()
                years_col = eps_all_df["year"].tolist()
                quarters_col = eps_all_df["quarter"].tolist()
                keep_mask_rec: list[bool] = []
                avail_after_rec: list[date] = []
                for d_ts, y_v, q_v in zip(dates_col, years_col, quarters_col):
                    q_d = d_ts.date()
                    key = _resolve_quarter_key(
                        q_d,
                        None if pd.isna(y_v) else y_v,
                        None if pd.isna(q_v) else q_v,
                    )
                    if key is None:
                        keep_mask_rec.append(False)
                        continue
                    try:
                        avail_after_rec.append(max(q_d, _quarter_available_after(key[0], key[1])))
                        keep_mask_rec.append(True)
                    except (TypeError, ValueError, OverflowError):
                        keep_mask_rec.append(False)
                if avail_after_rec:
                    eps_all_df = eps_all_df.loc[keep_mask_rec].copy()
                    eps_all_df["avail_after"] = avail_after_rec
                    for sid_key, grp in eps_all_df.groupby("stock_id", sort=False):
                        eps_by_sid[str(sid_key)] = grp

    consensus_by_sid = approved_consensus_map(db, as_of_d)
    market_val_map, pb_hist_by_sid = _load_daily_market_valuation_and_pb_history(
        db, as_of_d, pit_strict=False
    )
    catalyst_sids = approved_catalyst_stock_ids(db, as_of=as_of_d)
    cb_dilution_sids = set(convertible_dilution_map(db, as_of=as_of_d).keys())

    all_sids = {
        sid
        for sid in (set(pe_by_sid) | set(close_map) | set(stock_meta))
        if _is_equity_valuation_stock_id(sid)
    }
    snap_rows = _compute_valuation_records(
        all_sids=all_sids,
        as_of=as_of_d,
        close_map=close_map,
        stock_meta=stock_meta,
        pe_by_sid=pe_by_sid,
        eps_by_sid=eps_by_sid,
        rev_yoys_by_sid=rev_yoys_by_sid,
        revenue_map=revenue_map,
        capital_map=capital_map,
        consensus_by_sid=consensus_by_sid,
        market_val_map=market_val_map,
        pb_hist_by_sid=pb_hist_by_sid,
        catalyst_sids=catalyst_sids,
        cb_dilution_sids=cb_dilution_sids,
        split_cutoff_by_sid=split_cutoff_by_sid,
    )

    sql = """
    INSERT INTO valuation_snapshot(
      stock_id, as_of, forecast_eps, forecast_method, forecast_low_eps, forecast_high_eps,
      forecast_confidence, forecast_signal_count, ttm_eps, annual_eps_est,
      pe_q1, pe_q2, pe_q3, pe_q4, pe_q5,
      price_b1, price_b2, price_b3, price_b4, price_b5,
      current_close, tier, cycle_tier, eps_grade, pe_percentile, peer_pe_percentile,
      months_covered, status, valuation_method, band_metric, target_period, band_source,
      anchor_values_json, price_anchors_json, peer_count, status_reason,
      fair_price, upside_to_fair_pct, current_ps, pb_ratio, dividend_yield, official_pe,
      market_cap_billion, revenue_avg_yoy, latest_eps_quarter, eps_quarters_count,
      eps_source, has_consensus, has_catalyst, quality_flags_json, pb_reference_json,
      updated_at
    ) VALUES(
      :stock_id, :as_of, :forecast_eps, :forecast_method, :forecast_low_eps, :forecast_high_eps,
      :forecast_confidence, :forecast_signal_count, :ttm_eps, :annual_eps_est,
      :pe_q1, :pe_q2, :pe_q3, :pe_q4, :pe_q5,
      :price_b1, :price_b2, :price_b3, :price_b4, :price_b5,
      :current_close, :tier, :cycle_tier, :eps_grade, :pe_percentile, :peer_pe_percentile,
      :months_covered, :status, :valuation_method, :band_metric, :target_period, :band_source,
      :anchor_values_json, :price_anchors_json, :peer_count, :status_reason,
      :fair_price, :upside_to_fair_pct, :current_ps, :pb_ratio, :dividend_yield, :official_pe,
      :market_cap_billion, :revenue_avg_yoy, :latest_eps_quarter, :eps_quarters_count,
      :eps_source, :has_consensus, :has_catalyst, :quality_flags_json, :pb_reference_json,
      :updated_at
    )
    ON CONFLICT(stock_id) DO UPDATE SET
      as_of=excluded.as_of,
      forecast_eps=excluded.forecast_eps,
      forecast_method=excluded.forecast_method,
      forecast_low_eps=excluded.forecast_low_eps,
      forecast_high_eps=excluded.forecast_high_eps,
      forecast_confidence=excluded.forecast_confidence,
      forecast_signal_count=excluded.forecast_signal_count,
      ttm_eps=excluded.ttm_eps,
      annual_eps_est=excluded.annual_eps_est,
      pe_q1=excluded.pe_q1, pe_q2=excluded.pe_q2, pe_q3=excluded.pe_q3,
      pe_q4=excluded.pe_q4, pe_q5=excluded.pe_q5,
      price_b1=excluded.price_b1, price_b2=excluded.price_b2, price_b3=excluded.price_b3,
      price_b4=excluded.price_b4, price_b5=excluded.price_b5,
      current_close=excluded.current_close,
      tier=excluded.tier, cycle_tier=excluded.cycle_tier, eps_grade=excluded.eps_grade,
      pe_percentile=excluded.pe_percentile,
      peer_pe_percentile=excluded.peer_pe_percentile,
      months_covered=excluded.months_covered,
      status=excluded.status,
      valuation_method=excluded.valuation_method, band_metric=excluded.band_metric,
      target_period=excluded.target_period, band_source=excluded.band_source,
      anchor_values_json=excluded.anchor_values_json,
      price_anchors_json=excluded.price_anchors_json,
      peer_count=excluded.peer_count, status_reason=excluded.status_reason,
      fair_price=excluded.fair_price,
      upside_to_fair_pct=excluded.upside_to_fair_pct,
      current_ps=excluded.current_ps,
      pb_ratio=excluded.pb_ratio,
      dividend_yield=excluded.dividend_yield,
      official_pe=excluded.official_pe,
      market_cap_billion=excluded.market_cap_billion,
      revenue_avg_yoy=excluded.revenue_avg_yoy,
      latest_eps_quarter=excluded.latest_eps_quarter,
      eps_quarters_count=excluded.eps_quarters_count,
      eps_source=excluded.eps_source,
      has_consensus=excluded.has_consensus,
      has_catalyst=excluded.has_catalyst,
      quality_flags_json=excluded.quality_flags_json,
      pb_reference_json=excluded.pb_reference_json,
      updated_at=excluded.updated_at
    """
    written = upsert_many(db, sql, snap_rows)

    # Purge delisted / removed stocks no longer present in the active universe.
    existing_snap_sids = {
        str(r[0])
        for r in db.execute(text("SELECT stock_id FROM valuation_snapshot")).fetchall()
        if r and r[0]
    }
    stale_sids = sorted(existing_snap_sids - all_sids)
    if stale_sids:
        for idx in range(0, len(stale_sids), 500):
            chunk = stale_sids[idx : idx + 500]
            placeholders = ",".join(f":sid{n}" for n in range(len(chunk)))
            db.execute(
                text(f"DELETE FROM valuation_snapshot WHERE stock_id IN ({placeholders})"),
                {f"sid{n}": val for n, val in enumerate(chunk)},
            )
        db.commit()

    status_counts: dict[str, int] = {}
    for row in snap_rows:
        status_counts[row["status"]] = status_counts.get(row["status"], 0) + 1
    return {
        "stocks": len(snap_rows),
        "rows_upserted": written,
        "purged_stale": len(stale_sids),
        "as_of": as_of_iso,
        "status_counts": status_counts,
    }


_EMPTY_EPS_FRAME = pd.DataFrame()


def prepare_valuation_export_cache(
    db: Session,
    as_of: date | None = None,
) -> dict[str, Any]:
    """Preload compact, read-only valuation metadata and primary-date maps for static export."""
    table_cols: dict[str, set[str]] = {
        tbl: _table_columns(db, tbl) for tbl in _ALLOWED_INTROSPECT_TABLES
    }

    snapshots_by_sid: dict[str, dict[str, Any]] | None = {}
    as_of_counter: Counter[str] = Counter()
    if table_cols.get("valuation_snapshot"):
        try:
            for row in db.execute(text("SELECT * FROM valuation_snapshot")).fetchall():
                mapping = row._mapping
                sid_raw = mapping.get("stock_id")
                if not sid_raw:
                    continue
                sid = str(sid_raw).strip()
                if not sid:
                    continue
                snap_clean = _sanitize_row_floats({k: mapping[k] for k in mapping.keys()})
                snapshots_by_sid[sid] = snap_clean
                snap_as_of = snap_clean.get("as_of")
                if snap_as_of:
                    try:
                        as_of_counter[_to_date(snap_as_of).isoformat()] += 1
                    except (TypeError, ValueError):
                        pass
        except Exception:
            try:
                db.rollback()
            except Exception:
                pass
            snapshots_by_sid = None

    basic_by_sid: dict[str, tuple[Any, Any]] | None = {}
    basic_cols = table_cols.get("stock_basic", set())
    if "stock_id" in basic_cols:
        name_expr = "name" if "name" in basic_cols else "NULL"
        ind_expr = "industry" if "industry" in basic_cols else "NULL"
        try:
            for row in db.execute(
                text(f"SELECT stock_id, {name_expr}, {ind_expr} FROM stock_basic")
            ).fetchall():
                if row and row[0]:
                    basic_by_sid[str(row[0]).strip()] = (row[1], row[2])
        except Exception:
            try:
                db.rollback()
            except Exception:
                pass
            basic_by_sid = None

    theme_by_sid: dict[str, tuple[Any, Any, Any, Any]] | None = {}
    theme_cols = table_cols.get("stock_theme_cache", set())
    if "stock_id" in theme_cols:
        pg_expr = "precise_group" if "precise_group" in theme_cols else "NULL"
        tags_expr = "hot_tags" if "hot_tags" in theme_cols else "NULL"
        upd_expr = "updated_at" if "updated_at" in theme_cols else "NULL"
        t_ind_expr = "industry" if "industry" in theme_cols else "NULL"
        try:
            for row in db.execute(
                text(
                    f"""
                    SELECT stock_id, {pg_expr}, {tags_expr}, {upd_expr}, {t_ind_expr}
                    FROM stock_theme_cache
                    """
                )
            ).fetchall():
                if row and row[0]:
                    theme_by_sid[str(row[0]).strip()] = (row[1], row[2], row[3], row[4])
        except Exception:
            try:
                db.rollback()
            except Exception:
                pass
            theme_by_sid = None

    primary_as_of: date | None = None
    if as_of is not None:
        primary_as_of = _to_date(as_of)
    elif as_of_counter:
        primary_as_of = date.fromisoformat(as_of_counter.most_common(1)[0][0])
    else:
        primary_as_of = _latest_valid_kline_date(db)

    primary_as_of_iso = primary_as_of.isoformat() if primary_as_of is not None else None
    split_cutoffs_primary: dict[str, str] | None = None
    consensus_primary: dict[str, dict[str, Any]] | None = None
    catalysts_primary: dict[str, list[dict[str, Any]]] | None = None
    capital_primary: dict[str, dict[str, Any]] | None = None
    dmv_primary: dict[str, dict[str, Any]] | None = None
    eps_by_sid_primary: dict[str, pd.DataFrame] | None = None

    if primary_as_of is not None:
        try:
            split_cutoffs_primary = _detect_split_quarantine_cutoff_ym(
                db, primary_as_of, years=5
            )
        except Exception:
            try:
                db.rollback()
            except Exception:
                pass
            split_cutoffs_primary = None
        try:
            consensus_primary = approved_consensus_map(db, primary_as_of)
        except Exception:
            try:
                db.rollback()
            except Exception:
                pass
            consensus_primary = None
        try:
            catalysts_primary = approved_catalysts_map(db, as_of=primary_as_of)
        except Exception:
            try:
                db.rollback()
            except Exception:
                pass
            catalysts_primary = None
        try:
            capital_primary = latest_capital_map(db, as_of=primary_as_of)
        except Exception:
            try:
                db.rollback()
            except Exception:
                pass
            capital_primary = None
        try:
            dmv_primary = latest_daily_market_valuation_map(db, as_of=primary_as_of)
        except Exception:
            try:
                db.rollback()
            except Exception:
                pass
            dmv_primary = None

        eps_cols = table_cols.get("quarterly_eps", set())
        if eps_cols:
            diluted_expr = "eps_diluted" if "eps_diluted" in eps_cols else "NULL"
            year_expr = "year" if "year" in eps_cols else "NULL"
            quarter_expr = "quarter" if "quarter" in eps_cols else "NULL"
            source_expr = "source" if "source" in eps_cols else "NULL"
            source_filter = (
                "AND LOWER(COALESCE(source, '')) <> 'pe_implied'"
                if "source" in eps_cols
                else ""
            )
            eps_loaded_ok = False
            eps_all_rows: list[Any] = []
            try:
                eps_all_rows = db.execute(
                    text(
                        f"""
                        SELECT stock_id, date, eps_basic, {diluted_expr}, {year_expr}, {quarter_expr}, {source_expr}
                        FROM quarterly_eps
                        WHERE date <= :d AND eps_basic IS NOT NULL {source_filter}
                        ORDER BY stock_id, date
                        """
                    ),
                    {"d": primary_as_of_iso},
                ).fetchall()
                eps_loaded_ok = True
            except Exception:
                try:
                    db.rollback()
                except Exception:
                    pass
                eps_loaded_ok = False
            if eps_loaded_ok:
                eps_by_sid_primary = {}
                if eps_all_rows:
                    eps_all_df = pd.DataFrame(
                        eps_all_rows,
                        columns=["stock_id", "date", "eps_basic", "eps_diluted", "year", "quarter", "source"],
                    )
                    eps_all_df["stock_id"] = eps_all_df["stock_id"].astype(str)
                    eps_all_df["date"] = pd.to_datetime(eps_all_df["date"], errors="coerce")
                    eps_all_df["eps"] = pd.to_numeric(eps_all_df["eps_basic"], errors="coerce")
                    eps_all_df = eps_all_df.dropna(subset=["date", "eps"])
                    eps_all_df = eps_all_df[np.isfinite(eps_all_df["eps"].to_numpy(dtype=np.float64))]
                    eps_all_df = eps_all_df[~eps_all_df["source"].apply(_is_pe_implied_source)]
                    if not eps_all_df.empty:
                        dates_col = eps_all_df["date"].tolist()
                        years_col = eps_all_df["year"].tolist()
                        quarters_col = eps_all_df["quarter"].tolist()
                        keep_mask_rec: list[bool] = []
                        avail_after_rec: list[date] = []
                        for d_ts, y_v, q_v in zip(dates_col, years_col, quarters_col):
                            q_d = d_ts.date()
                            key = _resolve_quarter_key(
                                q_d,
                                None if pd.isna(y_v) else y_v,
                                None if pd.isna(q_v) else q_v,
                            )
                            if key is None:
                                keep_mask_rec.append(False)
                                continue
                            try:
                                avail_after_rec.append(max(q_d, _quarter_available_after(key[0], key[1])))
                                keep_mask_rec.append(True)
                            except (TypeError, ValueError, OverflowError):
                                keep_mask_rec.append(False)
                        if avail_after_rec:
                            eps_all_df = eps_all_df.loc[keep_mask_rec].copy()
                            eps_all_df["avail_after"] = avail_after_rec
                            for sid_key, grp in eps_all_df.groupby("stock_id", sort=False):
                                eps_by_sid_primary[str(sid_key)] = grp
        else:
            eps_by_sid_primary = {}

    return {
        "table_columns": table_cols,
        "snapshots_by_sid": snapshots_by_sid,
        "basic_by_sid": basic_by_sid,
        "theme_by_sid": theme_by_sid,
        "primary_as_of_iso": primary_as_of_iso,
        "split_cutoffs_primary": split_cutoffs_primary,
        "consensus_primary": consensus_primary,
        "catalysts_primary": catalysts_primary,
        "capital_primary": capital_primary,
        "dmv_primary": dmv_primary,
        "eps_by_sid_primary": eps_by_sid_primary,
    }


def get_valuation(
    db: Session,
    stock_id: str,
    as_of: date | None = None,
    *,
    export_cache: dict[str, Any] | None = None,
) -> dict[str, Any]:
    cached_table_cols = (
        export_cache.get("table_columns")
        if isinstance(export_cache, dict) and isinstance(export_cache.get("table_columns"), dict)
        else None
    )

    def _cols(table_name: str) -> set[str]:
        if cached_table_cols is not None and table_name in cached_table_cols:
            return cached_table_cols[table_name]
        return _table_columns(db, table_name)

    sid_key = str(stock_id).strip()
    snap: dict[str, Any] = {}
    if isinstance(export_cache, dict) and isinstance(export_cache.get("snapshots_by_sid"), dict):
        cached_snap = export_cache["snapshots_by_sid"].get(sid_key)
        if cached_snap:
            snap = dict(cached_snap)
    else:
        row = (
            db.execute(
                text("SELECT * FROM valuation_snapshot WHERE stock_id=:sid"),
                {"sid": stock_id},
            ).fetchone()
            if _cols("valuation_snapshot")
            else None
        )
        if row:
            cols = row._mapping.keys()
            snap = _sanitize_row_floats({k: row._mapping[k] for k in cols})

    if as_of is not None:
        as_of_d = _to_date(as_of)
    elif snap.get("as_of"):
        try:
            as_of_d = _to_date(snap["as_of"])
        except (TypeError, ValueError):
            as_of_d = taipei_today()
    else:
        as_of_d = taipei_today()
    as_of_iso = as_of_d.isoformat()
    as_of_ym = as_of_d.strftime("%Y-%m")
    use_primary_maps = bool(
        isinstance(export_cache, dict)
        and export_cache.get("primary_as_of_iso") == as_of_iso
    )

    if isinstance(export_cache, dict) and isinstance(export_cache.get("basic_by_sid"), dict):
        name_row = export_cache["basic_by_sid"].get(sid_key)
    else:
        basic_cols = _cols("stock_basic")
        name_row = None
        if "stock_id" in basic_cols:
            name_expr = "name" if "name" in basic_cols else "NULL"
            ind_expr = "industry" if "industry" in basic_cols else "NULL"
            name_row = db.execute(
                text(f"SELECT {name_expr}, {ind_expr} FROM stock_basic WHERE stock_id=:sid"),
                {"sid": stock_id},
            ).fetchone()

    if isinstance(export_cache, dict) and isinstance(export_cache.get("theme_by_sid"), dict):
        theme_row = export_cache["theme_by_sid"].get(sid_key)
    else:
        theme_cols = _cols("stock_theme_cache")
        theme_row = None
        if "stock_id" in theme_cols:
            pg_expr = "precise_group" if "precise_group" in theme_cols else "NULL"
            tags_expr = "hot_tags" if "hot_tags" in theme_cols else "NULL"
            upd_expr = "updated_at" if "updated_at" in theme_cols else "NULL"
            t_ind_expr = "industry" if "industry" in theme_cols else "NULL"
            theme_row = db.execute(
                text(
                    f"""
                    SELECT {pg_expr}, {tags_expr}, {upd_expr}, {t_ind_expr}
                    FROM stock_theme_cache
                    WHERE stock_id=:sid
                    """
                ),
                {"sid": stock_id},
            ).fetchone()
    theme_ind = str(theme_row[3] or "").strip() if theme_row else ""
    basic_ind = str(name_row[1] or "").strip() if name_row else ""
    raw_industry = theme_ind or basic_ind
    industry_norm = normalize_industry(raw_industry)
    precise_group = str(theme_row[0] or "").strip() if theme_row else ""

    # Single query on monthly_revenue feeds both estimate_eps YoY signals and revenue_history.
    rev_hist_items: list[dict[str, Any]] = []
    rev_yoys: list[float] = []
    rev_cols = _cols("monthly_revenue")
    if rev_cols:
        rev_expr = "revenue" if "revenue" in rev_cols else "NULL"
        ry_expr = "revenue_year" if "revenue_year" in rev_cols else "NULL"
        rm_expr = "revenue_month" if "revenue_month" in rev_cols else "NULL"
        yoy_expr = "yoy_pct" if "yoy_pct" in rev_cols else "NULL"
        rev_rows = db.execute(
            text(
                f"""
                SELECT date, {rev_expr}, {yoy_expr}, {ry_expr}, {rm_expr}
                FROM monthly_revenue
                WHERE stock_id=:sid AND date <= :d
                ORDER BY date DESC
                """
            ),
            {"sid": stock_id, "d": as_of_iso},
        ).fetchall()
        rev_entries: list[tuple[date, int, int, Any, Any]] = []
        seen_ym: set[tuple[int, int]] = set()
        for r in rev_rows:
            if not r or r[0] is None:
                continue
            try:
                d_obj = _to_date(r[0])
            except (TypeError, ValueError):
                continue
            ym_resolved = _resolve_revenue_ym(d_obj, r[3], r[4])
            if ym_resolved is None:
                continue
            y_i, m_i = ym_resolved
            rev_entries.append((d_obj, y_i, m_i, r[1], r[2]))
            if len(rev_hist_items) < 12:
                try:
                    avail_rev = max(d_obj, _monthly_revenue_available_after(y_i, m_i))
                except (TypeError, ValueError, OverflowError):
                    continue
                if avail_rev > as_of_d:
                    continue
                if (y_i, m_i) in seen_ym:
                    continue
                seen_ym.add((y_i, m_i))
                rev_hist_items.append(
                    {
                        "date": str(r[0]),
                        "revenue": _safe_finite_float(r[1]),
                        "yoy_pct": _safe_finite_float(r[2]),
                    }
                )
        _, rev_yoys = _extract_revenue_signals(rev_entries, as_of_d)

    est_kwargs: dict[str, Any] = {
        "prefetched_rev_yoys": rev_yoys,
        "prefetched_group": precise_group,
        "prefetched_industry": industry_norm,
        "pit_strict": True,
    }
    if use_primary_maps and export_cache is not None:
        eps_map = export_cache.get("eps_by_sid_primary")
        if isinstance(eps_map, dict):
            est_kwargs["prefetched_eps"] = eps_map.get(sid_key, _EMPTY_EPS_FRAME)
        cons_map = export_cache.get("consensus_primary")
        if isinstance(cons_map, dict):
            est_kwargs["prefetched_consensus"] = cons_map.get(sid_key)
            est_kwargs["has_prefetched_consensus"] = True
    elif not _cols("forward_eps_estimate"):
        est_kwargs["prefetched_consensus"] = None
        est_kwargs["has_prefetched_consensus"] = True

    est = estimate_eps(
        db,
        stock_id,
        as_of_d,
        **est_kwargs,
    )

    if use_primary_maps and export_cache is not None and isinstance(export_cache.get("split_cutoffs_primary"), dict):
        split_cutoff_ym = export_cache["split_cutoffs_primary"].get(sid_key)
    else:
        split_cutoff_ym = _detect_split_quarantine_cutoff_ym(
            db, as_of_d, years=5, stock_ids=[stock_id]
        ).get(str(stock_id))

    pe_hist: list[Any] = []
    if _cols("monthly_pe"):
        pe_params: dict[str, Any] = {"sid": stock_id, "as_of_ym": as_of_ym}
        split_clause = ""
        if split_cutoff_ym is not None:
            split_clause = "AND ym > :split_cutoff_ym"
            pe_params["split_cutoff_ym"] = split_cutoff_ym
        pe_hist = db.execute(
            text(
                f"""
                SELECT ym, pe, close_avg, ttm_eps
                FROM monthly_pe
                WHERE stock_id=:sid
                  AND pe IS NOT NULL AND pe > 0 AND pe < 200
                  AND ym <= :as_of_ym
                  {split_clause}
                ORDER BY ym DESC LIMIT 60
                """
            ),
            pe_params,
        ).fetchall()

    if snap:
        snap = _hydrate_snapshot_derived_fields(snap)
        snap["tier_rank"] = TIER_RANK.get(str(snap.get("tier") or ""), None)
        if snap.get("pb_ratio") is None and snap.get("dividend_yield") is None and snap.get("official_pe") is None:
            if use_primary_maps and export_cache is not None and isinstance(export_cache.get("dmv_primary"), dict):
                dmv = export_cache["dmv_primary"].get(sid_key)
            else:
                dmv = latest_daily_market_valuation(db, stock_id, as_of=as_of_d)
            if dmv:
                snap["pb_ratio"] = dmv.get("pb_ratio")
                snap["dividend_yield"] = dmv.get("dividend_yield")
                snap["official_pe"] = dmv.get("official_pe")
        _calibrate_eps_against_official_pe(
            sid=stock_id,
            name=str(name_row[0] or "") if name_row else "",
            est=est,
            current_close=_safe_finite_float(snap.get("current_close")),
            official_pe=_safe_finite_float(snap.get("official_pe")),
            has_split_cutoff=(split_cutoff_ym is not None),
            as_of_year=as_of_d.year,
        )

    band_anchors = _parse_json_float_list(snap.get("anchor_values_json"))
    price_anchors = _parse_json_float_list(snap.get("price_anchors_json"))

    pe_quantiles = [_safe_finite_float(snap.get(f"pe_q{i}")) for i in range(1, 6)]
    scenario_valuations = []
    close = _safe_finite_float(snap.get("current_close"))
    if snap.get("band_metric") == "pe" and len(band_anchors) == 6:
        metric_boundaries = band_anchors[1:]
        snap_annual_eps = _safe_finite_float(snap.get("annual_eps_est"))
        snap_forecast_method = str(snap.get("forecast_method") or "")
        snap_has_valid_pa = valid_price_anchors(price_anchors)
        unrounded_by_id = {
            "base": _safe_finite_float(est.get("forecast_eps")),
            "ttm": _safe_finite_float(est.get("ttm")),
            "reported": _safe_finite_float(est.get("ytd_annualized")),
            "revenue": _safe_finite_float(est.get("revenue_adjusted")),
            "high": _safe_finite_float(est.get("forecast_high_eps")),
        }
        for scenario in est.get("forecast_scenarios") or []:
            eps_value = _safe_finite_float(scenario.get("eps"))
            if eps_value is None or eps_value <= 0.0:
                continue
            sc_id = str(scenario.get("id") or "")
            exact_cand = unrounded_by_id.get(sc_id)
            calc_eps = (
                exact_cand
                if (
                    exact_cand is not None
                    and exact_cand > 0.0
                    and round(exact_cand, 4) == round(eps_value, 4)
                )
                else eps_value
            )
            is_aligned_base = (
                sc_id == "base"
                and snap_has_valid_pa
                and (not snap_forecast_method or str(scenario.get("method") or "") == snap_forecast_method)
                and (
                    snap_annual_eps is None
                    or round(snap_annual_eps, 4) == round(eps_value, 4)
                )
            )
            if is_aligned_base:
                scenario_pa = list(price_anchors)
                scenario_bounds = scenario_pa[1:]
                base_eps = snap_annual_eps if (snap_annual_eps is not None and snap_annual_eps > 0.0) else calc_eps
                sc_pe = (close / base_eps) if (close is not None and close > 0.0) else None
                if sc_pe is not None and not math.isfinite(sc_pe):
                    sc_pe = None
                sc_tier = _tier_from_price(close, scenario_bounds) if (close is not None and close > 0.0) else "未知"
            else:
                raw_pa = [a * calc_eps for a in band_anchors]
                if not all(math.isfinite(b) for b in raw_pa):
                    continue
                scenario_pa = [round(b, 2) for b in raw_pa]
                if not valid_price_anchors(scenario_pa):
                    continue
                scenario_bounds = scenario_pa[1:]
                sc_pe = (close / calc_eps) if (close is not None and close > 0.0) else None
                if sc_pe is not None and not math.isfinite(sc_pe):
                    sc_pe = None
                sc_tier = _tier_from_price(close, scenario_bounds) if (close is not None and close > 0.0) else "未知"
            scenario_valuations.append(
                {
                    **scenario,
                    "band_metric": "pe",
                    "metric_anchors": band_anchors,
                    "metric_boundaries": metric_boundaries,
                    "price_anchors": scenario_pa,
                    "price_bounds": scenario_bounds,
                    "tier": sc_tier,
                    "current_pe": sc_pe,
                }
            )
    elif (
        snap.get("band_metric") == "ps"
        and len(band_anchors) == 6
        and valid_price_anchors(price_anchors)
    ):
        scenario_valuations.append(
            {
                "id": "base",
                "label": "自動推薦：同業P/S",
                "eps": None,
                "method": "peer_ps",
                "confidence": "low_medium",
                "target_period": "TTM revenue",
                "source_count": int(snap.get("peer_count") or 0),
                "recommended": True,
                **_scenario_guidance("peer_ps"),
                "band_metric": "ps",
                "metric_anchors": band_anchors,
                "metric_boundaries": band_anchors[1:],
                "price_anchors": price_anchors,
                "price_bounds": price_anchors[1:],
                "tier": (snap.get("tier") or "未知") if (close is not None and close > 0.0) else "未知",
                "current_pe": None,
                "future_quarters": [],
            }
        )
    elif (
        snap.get("band_metric") == "pb"
        and len(band_anchors) == 6
        and valid_price_anchors(price_anchors)
    ):
        pb_method = (
            "own_pb"
            if (snap.get("valuation_method") == "own_pb" or snap.get("status") == "ok_own_pb")
            else "peer_pb"
        )
        scenario_valuations.append(
            {
                "id": "base",
                "label": "自動推薦：自身P/B" if pb_method == "own_pb" else "自動推薦：同業P/B",
                "eps": None,
                "method": pb_method,
                "confidence": "medium" if pb_method == "own_pb" else "low_medium",
                "target_period": "BVPS",
                "source_count": int(snap.get("peer_count") or 0),
                "recommended": True,
                **_scenario_guidance(pb_method),
                "band_metric": "pb",
                "metric_anchors": band_anchors,
                "metric_boundaries": band_anchors[1:],
                "price_anchors": price_anchors,
                "price_bounds": price_anchors[1:],
                "tier": (snap.get("tier") or "未知") if (close is not None and close > 0.0) else "未知",
                "current_pe": None,
                "future_quarters": [],
            }
        )

    primary_valuation = {
        "status": snap.get("status"),
        "reason": snap.get("status_reason"),
        "method": snap.get("valuation_method"),
        "forecast_method": snap.get("forecast_method"),
        "band_metric": snap.get("band_metric"),
        "target_period": snap.get("target_period"),
        "band_source": snap.get("band_source"),
        "metric_anchors": band_anchors,
        "metric_boundaries": band_anchors[1:] if len(band_anchors) == 6 else [],
        "price_anchors": price_anchors,
        "price_boundaries": price_anchors[1:] if len(price_anchors) == 6 else [],
        "tier": snap.get("tier"),
        "peer_count": int(snap.get("peer_count") or 0),
    }

    hot_tags: list[str] = []
    if theme_row:
        hot_tags = _parse_json_str_list(theme_row[1])

    has_cat_table = bool(_cols("catalyst_scenario"))
    if has_cat_table and use_primary_maps and export_cache is not None and isinstance(export_cache.get("catalysts_primary"), dict):
        cat_list = [dict(item) for item in export_cache["catalysts_primary"].get(sid_key, ())]
    else:
        cat_list = (
            catalyst_scenarios(db, stock_id, as_of=as_of_d)
            if has_cat_table
            else []
        )

    if use_primary_maps and export_cache is not None and isinstance(export_cache.get("capital_primary"), dict):
        cap_cached = export_cache["capital_primary"].get(sid_key)
        cap_info = (
            {
                **cap_cached,
                "convertible_bonds": list(cap_cached.get("convertible_bonds") or []),
            }
            if cap_cached is not None
            else None
        )
    else:
        cap_info = latest_capital(db, stock_id, as_of=as_of_d)

    has_cons_table = bool(_cols("forward_eps_estimate"))
    has_consensus = (
        bool(
            est.get("consensus") is not None
            and int((est.get("consensus") or {}).get("source_count") or 0) > 0
        )
        if has_cons_table
        else bool(snap.get("has_consensus"))
    )
    has_catalyst = bool(cat_list) if has_cat_table else bool(snap.get("has_catalyst"))
    if snap:
        snap["has_consensus"] = has_consensus
        snap["has_catalyst"] = has_catalyst

    return _sanitize_json_finite(
        {
            "stock_id": stock_id,
            "name": str(name_row[0] or "") if name_row else "",
            "industry": industry_norm,
            "precise_group": precise_group,
            "hot_tags": hot_tags,
            "theme_updated_at": str(theme_row[2] or "") if theme_row else "",
            "as_of": as_of_iso,
            "snapshot": snap,
            "estimates": est,
            "fair_price": snap.get("fair_price"),
            "upside_to_fair_pct": snap.get("upside_to_fair_pct"),
            "current_ps": snap.get("current_ps"),
            "pb_ratio": snap.get("pb_ratio"),
            "dividend_yield": snap.get("dividend_yield"),
            "official_pe": snap.get("official_pe"),
            "market_cap_billion": snap.get("market_cap_billion"),
            "peer_pe_percentile": snap.get("peer_pe_percentile"),
            "revenue_avg_yoy": snap.get("revenue_avg_yoy") if snap else est.get("revenue_avg_yoy"),
            "latest_eps_quarter": snap.get("latest_eps_quarter") if snap else est.get("latest_eps_quarter"),
            "eps_quarters_count": snap.get("eps_quarters_count") if snap else est.get("eps_quarters_count", 0),
            "eps_source": snap.get("eps_source") if snap else est.get("eps_source"),
            "has_consensus": has_consensus,
            "has_catalyst": has_catalyst,
            "quality_flags": snap.get("quality_flags") if snap else list(est.get("risk_flags") or []),
            "pb_reference": snap.get("pb_reference") if snap else None,
            "pe_history": [
                {
                    "ym": r[0],
                    "pe": _safe_finite_float(r[1]),
                    "close_avg": _safe_finite_float(r[2]),
                    "ttm_eps": _safe_finite_float(r[3]),
                }
                for r in pe_hist
            ],
            "revenue_history": rev_hist_items,
            "tiers": TIERS,
            "price_bounds": {
                "b1": _safe_finite_float(snap.get("price_b1")),
                "b2": _safe_finite_float(snap.get("price_b2")),
                "b3": _safe_finite_float(snap.get("price_b3")),
                "b4": _safe_finite_float(snap.get("price_b4")),
                "b5": _safe_finite_float(snap.get("price_b5")),
            },
            "pe_quantiles": pe_quantiles,
            "scenario_valuations": scenario_valuations,
            "primary_valuation": primary_valuation,
            "consensus": est.get("consensus"),
            "peer_basis": {
                "source": snap.get("band_source"),
                "sample_count": int(snap.get("peer_count") or 0),
                "metric": snap.get("band_metric"),
                "precise_group": precise_group,
                "industry": industry_norm,
            },
            "capital": cap_info,
            "catalyst_scenarios": cat_list,
        }
    )


def list_valuations(
    db: Session,
    tier: str | None = None,
    min_eps: float | None = None,
    grade: str | None = None,
    status: str | None = None,
    q: str | None = None,
    stock_ids: str | None = None,
    sort: str = "annual_eps_est",
    direction: str = "desc",
    limit: int = 200,
    offset: int = 0,
    *,
    industry: str | None = None,
    precise_group: str | None = None,
    forecast_method: str | None = None,
    confidence: str | None = None,
) -> list[dict[str, Any]]:
    snap_cols = _table_columns(db, "valuation_snapshot")
    if not snap_cols:
        return []
    basic_cols = _table_columns(db, "stock_basic")
    has_basic_table = "stock_id" in basic_cols
    theme_cols = _table_columns(db, "stock_theme_cache")
    has_theme_table = "stock_id" in theme_cols

    name_select_expr = "s.name" if (has_basic_table and "name" in basic_cols) else "NULL"
    s_ind_expr = "TRIM(s.industry)" if (has_basic_table and "industry" in basic_cols) else "''"
    if has_theme_table and "industry" in theme_cols:
        eff_ind_expr = f"COALESCE(NULLIF(TRIM(stc.industry), ''), {s_ind_expr}, '')"
    else:
        eff_ind_expr = f"COALESCE({s_ind_expr}, '')"
    pg_select_expr = (
        "stc.precise_group"
        if (has_theme_table and "precise_group" in theme_cols)
        else "NULL"
    )
    tags_select_expr = (
        "COALESCE(stc.hot_tags, '[]')"
        if (has_theme_table and "hot_tags" in theme_cols)
        else "'[]'"
    )
    theme_upd_select_expr = (
        "stc.updated_at"
        if (has_theme_table and "updated_at" in theme_cols)
        else "NULL"
    )
    basic_join = "LEFT JOIN stock_basic s ON s.stock_id = v.stock_id" if has_basic_table else ""
    theme_join = "LEFT JOIN stock_theme_cache stc ON stc.stock_id = v.stock_id" if has_theme_table else ""

    clauses = ["1=1"]
    params: dict[str, Any] = {"lim": limit, "off": offset}
    if tier:
        clauses.append("v.tier = :tier")
        params["tier"] = tier
    if grade:
        clauses.append("v.eps_grade = :grade")
        params["grade"] = grade
    if status:
        clauses.append("v.status = :status")
        params["status"] = status
    if min_eps is not None:
        clauses.append("v.annual_eps_est >= :min_eps")
        params["min_eps"] = min_eps
    if industry:
        norm_ind = normalize_industry(industry)
        matching_raw = sorted(
            {norm_ind, str(industry).strip()}
            | {code for code, label in _INDUSTRY_CODE_MAP.items() if label == norm_ind}
            | {code.lstrip("0") for code, label in _INDUSTRY_CODE_MAP.items() if label == norm_ind and code.lstrip("0")}
        )
        ind_placeholders = ",".join(f":ind{i}" for i in range(len(matching_raw)))
        clauses.append(f"{eff_ind_expr} IN ({ind_placeholders})")
        for i, val in enumerate(matching_raw):
            params[f"ind{i}"] = val
    if precise_group:
        if has_theme_table and "precise_group" in theme_cols:
            clauses.append("COALESCE(stc.precise_group, '') = :precise_group")
            params["precise_group"] = precise_group.strip()
        else:
            clauses.append("1=0")
    if forecast_method:
        clauses.append("v.forecast_method = :forecast_method")
        params["forecast_method"] = forecast_method.strip()
    if confidence and "forecast_confidence" in snap_cols:
        clauses.append("v.forecast_confidence = :confidence")
        params["confidence"] = confidence.strip()
    if q:
        q_clean = q.strip()
        q_lower = q_clean.lower()
        search_parts = ["v.stock_id LIKE :kw", f"{eff_ind_expr} LIKE :kw"]
        if has_basic_table and "name" in basic_cols:
            search_parts.append("COALESCE(s.name, '') LIKE :kw")
        if has_basic_table and "industry" in basic_cols:
            search_parts.append("COALESCE(s.industry, '') LIKE :kw")
        if q_clean:
            q_matched_codes = sorted(
                {
                    raw_code
                    for code, label in _INDUSTRY_CODE_MAP.items()
                    if q_lower in normalize_industry(code).lower() or q_lower in label.lower()
                    for raw_code in ({code, code.lstrip("0")} if code.lstrip("0") else {code})
                }
            )
            if q_matched_codes:
                code_placeholders = ",".join(
                    f":q_ind_code_{i}" for i in range(len(q_matched_codes))
                )
                search_parts.append(f"{eff_ind_expr} IN ({code_placeholders})")
                if has_basic_table and "industry" in basic_cols:
                    search_parts.append(f"TRIM(COALESCE(s.industry, '')) IN ({code_placeholders})")
                for i, code_val in enumerate(q_matched_codes):
                    params[f"q_ind_code_{i}"] = code_val
        if has_theme_table and "precise_group" in theme_cols:
            search_parts.append("COALESCE(stc.precise_group, '') LIKE :kw")
        if has_theme_table and "hot_tags" in theme_cols:
            search_parts.append("COALESCE(stc.hot_tags, '') LIKE :kw")
        clauses.append(f"({' OR '.join(search_parts)})")
        params["kw"] = f"%{q_clean}%"
    if stock_ids:
        ids = [s.strip() for s in stock_ids.split(",") if s.strip()]
        if ids:
            placeholders = ",".join(f":sid{i}" for i in range(len(ids)))
            clauses.append(f"v.stock_id IN ({placeholders})")
            for i, sid in enumerate(ids):
                params[f"sid{i}"] = sid

    fair_price_sql = (
        "v.fair_price"
        if "fair_price" in snap_cols
        else "CASE WHEN v.price_b2 > 0 AND v.price_b3 > 0 THEN (v.price_b2 + v.price_b3) / 2.0 ELSE NULL END"
    )
    upside_sql = (
        "v.upside_to_fair_pct"
        if "upside_to_fair_pct" in snap_cols
        else "CASE WHEN v.price_b2 > 0 AND v.price_b3 > 0 AND v.current_close > 0 THEN (((v.price_b2 + v.price_b3) / 2.0) / v.current_close - 1.0) * 100.0 ELSE NULL END"
    )
    order_exprs = {
        "stock_id": "CAST(v.stock_id AS INTEGER)",
        "name": "s.name" if (has_basic_table and "name" in basic_cols) else "v.stock_id",
        "annual_eps_est": "v.annual_eps_est",
        "forecast_eps": "v.forecast_eps",
        "current_pe": "current_pe",
        "pe": "current_pe",
        "pe_percentile": "v.pe_percentile",
        "peer_pe_percentile": "v.peer_pe_percentile" if "peer_pe_percentile" in snap_cols else "NULL",
        "current_close": "v.current_close",
        "tier": "tier_rank",
        "tier_rank": "tier_rank",
        "months_covered": "v.months_covered",
        "updated_at": "v.updated_at",
        "fair_price": fair_price_sql,
        "upside_to_fair_pct": upside_sql,
        "current_ps": "v.current_ps" if "current_ps" in snap_cols else "NULL",
        "pb_ratio": "v.pb_ratio" if "pb_ratio" in snap_cols else "NULL",
        "dividend_yield": "v.dividend_yield" if "dividend_yield" in snap_cols else "NULL",
        "official_pe": "v.official_pe" if "official_pe" in snap_cols else "NULL",
        "market_cap_billion": "v.market_cap_billion" if "market_cap_billion" in snap_cols else "NULL",
        "revenue_avg_yoy": "v.revenue_avg_yoy" if "revenue_avg_yoy" in snap_cols else "NULL",
    }
    order_expr = order_exprs.get(sort, "v.annual_eps_est")
    direction_sql = "ASC" if str(direction).lower() == "asc" else "DESC"
    band_metric_guard = (
        "AND COALESCE(v.band_metric, '') NOT IN ('ps', 'pb')"
        if "band_metric" in snap_cols
        else ""
    )
    sql = f"""
    SELECT
      v.*,
      {name_select_expr} AS name,
      {eff_ind_expr} AS industry,
      {pg_select_expr} AS precise_group,
      {tags_select_expr} AS hot_tags,
      {theme_upd_select_expr} AS theme_updated_at,
      CASE
        WHEN typeof(v.current_close) IN ('integer', 'real')
         AND typeof(v.annual_eps_est) IN ('integer', 'real')
         AND v.current_close > 0 AND v.current_close < 9e999
         AND v.annual_eps_est > 0 AND v.annual_eps_est < 9e999
         AND COALESCE(v.status, '') NOT IN ('ok_peer_ps', 'ok_own_pb', 'ok_peer_pb')
         {band_metric_guard}
         AND (CAST(v.current_close AS REAL) / CAST(v.annual_eps_est AS REAL)) < 9e999
         AND (CAST(v.current_close AS REAL) / CAST(v.annual_eps_est AS REAL)) > -9e999
        THEN CAST(v.current_close AS REAL) / CAST(v.annual_eps_est AS REAL)
        ELSE NULL
      END AS current_pe,
      CASE v.tier
        WHEN '特價' THEN 0
        WHEN '便宜' THEN 1
        WHEN '合理' THEN 2
        WHEN '偏高' THEN 3
        WHEN '昂貴' THEN 4
        WHEN '瘋狂' THEN 5
        ELSE NULL
      END AS tier_rank
    FROM valuation_snapshot v
    {basic_join}
    {theme_join}
    WHERE {' AND '.join(clauses)}
    ORDER BY {order_expr} {direction_sql} NULLS LAST, CAST(v.stock_id AS INTEGER) ASC
    LIMIT :lim OFFSET :off
    """
    rows = db.execute(text(sql), params).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        m = _sanitize_row_floats(dict(r._mapping))
        m["industry"] = normalize_industry(m.get("industry"))
        m["hot_tags"] = _parse_json_str_list(m.get("hot_tags"))
        if m.get("precise_group") is None:
            m["precise_group"] = ""
        m = _hydrate_snapshot_derived_fields(m)
        out.append(_sanitize_json_finite(m))
    return out


def valuation_detail_index(
    db: Session,
    quarters: int = 8,
    as_of: date | None = None,
) -> dict[str, Any]:
    """Compact all-market EPS history for the static valuation board.

    The full valuation list already contains snapshot metrics. Keeping just the
    recent reported quarters in one index lets every valuation card render an
    EPS chart without exporting thousands of per-stock valuation files.
    """
    q_limit = max(4, min(int(quarters or 8), 12))
    if as_of is not None:
        as_of_d = _to_date(as_of)
    else:
        snap_as_of: Any = None
        if _table_columns(db, "valuation_snapshot"):
            snap_as_of = db.execute(text("SELECT MAX(as_of) FROM valuation_snapshot")).scalar()
        if snap_as_of:
            try:
                as_of_d = _to_date(snap_as_of)
            except (TypeError, ValueError):
                as_of_d = taipei_today()
        else:
            as_of_d = taipei_today()

    eps_cols = _table_columns(db, "quarterly_eps")
    if not eps_cols:
        return {"count": 0, "quarters": q_limit, "as_of": as_of_d.isoformat(), "items": []}

    year_expr = "year" if "year" in eps_cols else "NULL"
    quarter_expr = "quarter" if "quarter" in eps_cols else "NULL"
    source_expr = "source" if "source" in eps_cols else "NULL"
    source_filter = "AND LOWER(COALESCE(source, '')) <> 'pe_implied'" if "source" in eps_cols else ""
    rows = db.execute(
        text(
            f"""
            SELECT stock_id, date, eps_basic, {year_expr}, {quarter_expr}, {source_expr}
            FROM quarterly_eps
            WHERE eps_basic IS NOT NULL AND date <= :d {source_filter}
            ORDER BY stock_id, date DESC
            """
        ),
        {"d": as_of_d.isoformat()},
    ).fetchall()

    grouped: dict[str, dict[tuple[int, int], tuple[date, dict[str, Any]]]] = {}
    for row in rows:
        sid = str(row[0] or "").strip()
        if not sid or _is_pe_implied_source(row[5]):
            continue
        eps = _safe_finite_float(row[2])
        if eps is None or row[1] is None:
            continue
        try:
            q_d = _to_date(row[1])
        except (TypeError, ValueError):
            continue
        key = _resolve_quarter_key(q_d, row[3], row[4])
        if key is None:
            continue
        y_i, q_i = key
        try:
            avail_after = max(q_d, _quarter_available_after(y_i, q_i))
        except (TypeError, ValueError, OverflowError):
            continue
        if avail_after > as_of_d:
            continue
        src_clean = str(row[5]).strip() if row[5] else None
        per_sid = grouped.setdefault(sid, {})
        prev = per_sid.get(key)
        if prev is None or q_d >= prev[0]:
            per_sid[key] = (
                q_d,
                {
                    "date": str(row[1]),
                    "eps": eps,
                    "year": y_i,
                    "quarter": q_i,
                    "source": src_clean,
                },
            )

    items = []
    for sid, q_dict in sorted(grouped.items()):
        ordered = [q_dict[k][1] for k in sorted(q_dict.keys())][-q_limit:]
        items.append({"stock_id": sid, "recent_quarters": ordered})
    return _sanitize_json_finite(
        {"count": len(items), "quarters": q_limit, "as_of": as_of_d.isoformat(), "items": items}
    )
