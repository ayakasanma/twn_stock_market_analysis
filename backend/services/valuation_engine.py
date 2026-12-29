# backend/services/valuation_engine.py - EPS 預估與六階估值
from __future__ import annotations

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
from backend.services.valuation_inputs import (
    approved_consensus,
    approved_consensus_map,
    catalyst_scenarios,
    latest_capital,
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
    "cycle_high": {
        "applicability": "循環股景氣上緣壓力測試",
        "limitations": "不是自動推薦基準，不能視為公司財測",
    },
    "peer_ps": {
        "applicability": "EPS非正但營收與股本可用的轉折或成長股",
        "limitations": "未反映毛利率與費用結構差異，不可冒充PE",
    },
}
CYCLICAL_GROUP_MARKERS = (
    "記憶體",
    "被動元件-MLCC",
    "被動元件-晶片電阻",
    "面板",
    "鋼鐵",
    "航運",
)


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


def _eps_grade(annual_eps: float | None) -> str:
    if annual_eps is None or annual_eps < 10:
        return "無"
    for threshold, grade in EPS_GRADES:
        if annual_eps >= threshold:
            return grade
    return "無"


def _tier_from_price(price: float, bounds: list[float]) -> str:
    """bounds = [b1..b5] price breakpoints for 6 tiers."""
    if not bounds or len(bounds) < 5:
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
    """Build six stable valuation anchors from a bounded, trimmed sample."""
    clean = [
        float(v)
        for v in values
        if v is not None and math.isfinite(float(v)) and 0 < float(v) < 200
    ]
    if tail_limit is not None and tail_limit > 0:
        clean = clean[-tail_limit:]
    clean.sort()
    if len(clean) < min_samples:
        return None
    trim = int(len(clean) * 0.10)
    trimmed = clean[trim : len(clean) - trim] if trim and len(clean) - trim * 2 >= 4 else clean
    if len(trimmed) < 4:
        return None
    sample_n = min(10, max(4, int(len(trimmed) * 0.20)))
    sample_n = min(sample_n, len(trimmed) // 2)
    low = float(np.mean(trimmed[:sample_n]))
    high = float(np.mean(trimmed[-sample_n:]))
    if not np.isfinite(low) or not np.isfinite(high) or low <= 0 or high <= low:
        return None
    step = (high - low) / 5.0
    anchors = [round(low + step * idx, 6) for idx in range(6)]
    return anchors if all(anchors[idx] < anchors[idx + 1] for idx in range(5)) else None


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
    inferred_year = fallback_year or date.today().year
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
    rows = db.execute(
        text(
            f"""
            SELECT date, eps_basic, {diluted_expr}, {year_expr}, {quarter_expr}, {source_expr}
            FROM quarterly_eps
            WHERE stock_id=:sid AND date<=:d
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
    return df.dropna(subset=["date", "eps"])


def _ttm_eps_at(df: pd.DataFrame, on_date: date) -> float | None:
    if df.empty:
        return None
    if "avail_after" in df.columns:
        avail = df[(df["date"] <= pd.Timestamp(on_date)) & (df["avail_after"] <= on_date)]
    else:
        sub = df[df["date"] <= pd.Timestamp(on_date)]
        if sub.empty:
            return None
        dates_col = sub["date"].tolist()
        years_col = sub["year"].tolist() if "year" in sub.columns else [None] * len(dates_col)
        quarters_col = sub["quarter"].tolist() if "quarter" in sub.columns else [None] * len(dates_col)
        mask: list[bool] = []
        for d, y, q in zip(dates_col, years_col, quarters_col):
            try:
                y_i = int(y) if pd.notna(y) else d.year
                q_i = int(q) if pd.notna(q) else ((d.month - 1) // 3 + 1)
                mask.append(_quarter_available_after(y_i, q_i) <= on_date)
            except (TypeError, ValueError, OverflowError):
                mask.append(False)
        avail = sub.loc[mask]
    if avail.empty:
        return None
    tail = avail.sort_values("date").tail(4)
    if len(tail) < 1:
        return None
    with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
        val = float(tail["eps"].sum())
    return val if math.isfinite(val) else None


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
                y_i = int(y) if pd.notna(y) else d.year
                q_i = int(q) if pd.notna(q) else ((d.month - 1) // 3 + 1)
                aa = _quarter_available_after(y_i, q_i)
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
    return isinstance(val, bool) or (
        type(val).__name__ == "bool" and getattr(type(val), "__module__", "") == "numpy"
    )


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


def build_monthly_pe(db: Session, years: int = 5) -> dict[str, Any]:
    ensure_valuation_tables(db)
    end = date.today()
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

    eps_rows = db.execute(
        text(
            """
            SELECT stock_id, date, eps_basic, year, quarter
            FROM quarterly_eps
            WHERE eps_basic IS NOT NULL
            ORDER BY stock_id, date
            """
        )
    ).fetchall()

    # Precompute effective availability date once per quarterly EPS row: O(Q) instead of O(M * Q).
    eps_by_sid: dict[str, list[tuple[date, date, float]]] = {}
    for sid_raw, d_raw, eps_raw, y_raw, q_raw in eps_rows:
        if not sid_raw or not d_raw or eps_raw is None:
            continue
        try:
            eps_val = float(eps_raw)
            if not math.isfinite(eps_val):
                continue
            q_date = date.fromisoformat(str(d_raw)[:10])
        except (TypeError, ValueError):
            continue
        try:
            y_int = int(y_raw) if y_raw is not None else q_date.year
            q_int = int(q_raw) if q_raw is not None else ((q_date.month - 1) // 3 + 1)
            avail_after = max(q_date, _quarter_available_after(y_int, q_int))
        except (TypeError, ValueError, OverflowError):
            continue
        eps_by_sid.setdefault(str(sid_raw), []).append((avail_after, q_date, eps_val))
    for entries in eps_by_sid.values():
        entries.sort(key=lambda item: (item[0], item[1]))

    out_rows: list[dict[str, Any]] = []
    now_s = datetime.now().isoformat(timespec="seconds")
    month_end_cache: dict[str, date] = {}
    for sid, month_list in monthly_by_sid.items():
        q_entries = eps_by_sid.get(sid)
        q_len = len(q_entries) if q_entries else 0
        q_ptr = 0
        available_by_qdate: list[tuple[date, float]] = []
        for ym, close_avg in month_list:
            month_end = month_end_cache.get(ym)
            if month_end is None:
                try:
                    month_end = _month_end_date(ym)
                except (TypeError, ValueError, OverflowError):
                    continue
                month_end_cache[ym] = month_end
            if q_entries:
                added = False
                while q_ptr < q_len and q_entries[q_ptr][0] <= month_end:
                    available_by_qdate.append((q_entries[q_ptr][1], q_entries[q_ptr][2]))
                    q_ptr += 1
                    added = True
                if added and len(available_by_qdate) > 1:
                    available_by_qdate.sort(key=lambda item: item[0])
                ttm_raw = (
                    sum(val for _, val in available_by_qdate[-4:])
                    if available_by_qdate
                    else None
                )
                ttm = ttm_raw if (ttm_raw is not None and math.isfinite(ttm_raw)) else None
            else:
                ttm = None
            close_clean = close_avg if (close_avg is not None and math.isfinite(close_avg)) else None
            pe_raw = (close_clean / ttm) if (close_clean is not None and ttm is not None and ttm > 0) else None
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
    pit_strict: bool = False,
) -> dict[str, Any]:
    """Build a transparent 12-month EPS estimate from reported data only.

    TTM remains the fallback. When a company has clear reported acceleration,
    the model can use the current reported run-rate and the latest monthly
    revenue YoY. This matters most for cyclical groups, where TTM is late at a
    trough-to-upcycle transition. Low/base/high cases remain visible so an
    optimistic scenario is never presented as a fact.
    """
    as_of = _to_date(as_of) if as_of is not None else date.today()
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

    ytd_annualized = None
    if not reported.empty:
        ytd = reported[(reported["date"].dt.year == as_of.year) & (reported["date"] <= pd.Timestamp(as_of))]
        if not ytd.empty:
            with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
                ytd_sum = float(ytd["eps"].sum())
                if math.isfinite(ytd_sum):
                    ytd_cand = ytd_sum / len(ytd) * 4.0
                else:
                    ytd_arr = pd.to_numeric(ytd["eps"], errors="coerce").to_numpy(dtype=np.float64)
                    ytd_arr = ytd_arr[np.isfinite(ytd_arr)]
                    ytd_cand = (
                        float((ytd_arr / float(ytd_arr.size)).sum()) * 4.0
                        if ytd_arr.size > 0
                        else float("nan")
                    )
            if math.isfinite(ytd_cand):
                ytd_annualized = ytd_cand

    latest_eps = None
    previous_eps = None
    same_quarter_last_year = None
    qoq_growth_pct = None
    yoy_growth_pct = None
    if not reported.empty:
        tail = reported.tail(2)
        latest = tail.iloc[-1]
        latest_eps = _finite_float(latest["eps"])
        if len(tail) >= 2:
            previous_eps = _finite_float(tail.iloc[-2]["eps"])
            if latest_eps is not None and previous_eps is not None and abs(previous_eps) >= 0.25:
                qoq_cand = (latest_eps - previous_eps) / abs(previous_eps) * 100.0
                if math.isfinite(qoq_cand):
                    qoq_growth_pct = qoq_cand
        if pd.notna(latest.get("year")) and pd.notna(latest.get("quarter")):
            same = reported[
                (reported["year"] == int(latest["year"]) - 1)
                & (reported["quarter"] == int(latest["quarter"]))
            ]
            if not same.empty:
                same_quarter_last_year = _finite_float(same.iloc[-1]["eps"])
                if latest_eps is not None and same_quarter_last_year is not None and abs(same_quarter_last_year) >= 0.25:
                    yoy_cand = (latest_eps - same_quarter_last_year) / abs(same_quarter_last_year) * 100.0
                    if math.isfinite(yoy_cand):
                        yoy_growth_pct = yoy_cand

    if prefetched_rev_yoys is not None:
        yoys = [fv for v in prefetched_rev_yoys if (fv := _finite_float(v)) is not None]
    elif pit_strict and db is not None:
        rev_cols = _table_columns(db, "monthly_revenue")
        yoys = []
        if rev_cols:
            ry_expr = "revenue_year" if "revenue_year" in rev_cols else "NULL"
            rm_expr = "revenue_month" if "revenue_month" in rev_cols else "NULL"
            yoy_expr = "yoy_pct" if "yoy_pct" in rev_cols else "NULL"
            rev_rows = db.execute(
                text(
                    f"""
                    SELECT date, {ry_expr}, {rm_expr}, {yoy_expr}
                    FROM monthly_revenue
                    WHERE stock_id=:sid AND date<=:d
                    ORDER BY date DESC
                    """
                ),
                {"sid": stock_id, "d": as_of.isoformat()},
            ).fetchall()
            eligible_rows: list[Any] = []
            for r in rev_rows:
                if not r or r[0] is None:
                    continue
                try:
                    d_obj = _to_date(r[0])
                except (TypeError, ValueError):
                    continue
                try:
                    y_int = int(r[1]) if r[1] is not None else d_obj.year
                    m_int = int(r[2]) if r[2] is not None else d_obj.month
                    if not (1 <= m_int <= 12):
                        m_int = d_obj.month
                    avail_rev = max(d_obj, _monthly_revenue_available_after(y_int, m_int))
                except (TypeError, ValueError, OverflowError):
                    continue
                if avail_rev <= as_of:
                    eligible_rows.append(r[3])
                    if len(eligible_rows) >= 3:
                        break
            yoys = [fv for v in eligible_rows if (fv := _finite_float(v)) is not None]
    elif db is not None:
        rev_rows = db.execute(
            text(
                """
                SELECT yoy_pct FROM monthly_revenue
                WHERE stock_id=:sid AND date<=:d
                ORDER BY date DESC LIMIT 3
                """
            ),
            {"sid": stock_id, "d": as_of.isoformat()},
        ).fetchall()
        yoys = [fv for r in rev_rows if r and (fv := _finite_float(r[0])) is not None]
    else:
        yoys = []
    if len(yoys) >= 3:
        raw_yoy_avg = sum(yoys) / len(yoys)
        if not math.isfinite(raw_yoy_avg):
            raw_yoy_avg = sum(y / len(yoys) for y in yoys)
        revenue_avg_yoy: float | None = raw_yoy_avg if math.isfinite(raw_yoy_avg) else None
    else:
        revenue_avg_yoy = None
    revenue_adjusted = None
    if ttm is not None and math.isfinite(ttm) and ttm > 0 and revenue_avg_yoy is not None:
        # A half-elasticity prevents a revenue spike from becoming a one-for-one
        # EPS assumption; the cap protects a small TTM denominator at a trough.
        factor = _cap(1.0 + (revenue_avg_yoy / 100.0) * 0.5, 0.55, 6.0)
        rev_adj_cand = ttm * factor
        if math.isfinite(rev_adj_cand):
            revenue_adjusted = rev_adj_cand

    precise_group = prefetched_group if prefetched_group is not None else _forecast_group(db, stock_id)
    is_cyclical = any(marker in precise_group for marker in CYCLICAL_GROUP_MARKERS)
    signal_count = 0
    if (
        ytd_annualized is not None
        and ttm is not None
        and ytd_annualized > 0
        and (ttm <= 0 or ytd_annualized > ttm * 1.15)
    ):
        signal_count += 1
    if latest_eps is not None and qoq_growth_pct is not None and qoq_growth_pct >= 25:
        signal_count += 1
    if latest_eps is not None and (
        (
            same_quarter_last_year is not None
            and same_quarter_last_year <= 0
            and (latest_eps > 0 or latest_eps > same_quarter_last_year)
        )
        or (yoy_growth_pct is not None and yoy_growth_pct >= 25)
    ):
        signal_count += 1
    if revenue_avg_yoy is not None and revenue_avg_yoy >= 30:
        signal_count += 1
    if is_cyclical and signal_count >= 2:
        signal_count += 1

    forecast_eps = ttm
    forecast_method = DEFAULT_FORECAST_METHOD
    if forecast_eps is None and ytd_annualized is not None:
        forecast_eps = ytd_annualized
        forecast_method = "ytd_annualized"
    elif forecast_eps is None and revenue_adjusted is not None:
        forecast_eps = revenue_adjusted
        forecast_method = "revenue_adjusted"

    if forecast_eps is not None and ytd_annualized is not None and signal_count >= 2:
        if ytd_annualized > forecast_eps:
            forecast_eps = ytd_annualized
            forecast_method = "reported_run_rate"

    # A memory/passive-component upcycle shows in monthly revenue before the
    # following three earnings reports. The stronger path needs both a positive
    # reported quarter and multiple independent acceleration signals.
    if (
        forecast_eps is not None
        and revenue_adjusted is not None
        and is_cyclical
        and latest_eps is not None
        and latest_eps > 0
        and revenue_avg_yoy is not None
        and revenue_avg_yoy >= 80
        and signal_count >= 3
        and revenue_adjusted > forecast_eps
    ):
        forecast_eps = revenue_adjusted
        forecast_method = "cyclical_revenue_run_rate"
    elif (
        forecast_eps is not None
        and revenue_adjusted is not None
        and revenue_avg_yoy is not None
        and revenue_avg_yoy >= 60
        and signal_count >= 3
        and revenue_adjusted > forecast_eps
    ):
        forecast_eps = revenue_adjusted
        forecast_method = "revenue_run_rate"

    forecast_low_eps = None
    forecast_high_eps = None
    forecast_confidence = "low"
    if forecast_eps is not None and not math.isfinite(float(forecast_eps)):
        forecast_eps = None
    if forecast_eps is not None and forecast_eps > 0:
        downside_ratio = 0.55 if is_cyclical else 0.75
        low_cand = max(float(ttm) if (ttm is not None and math.isfinite(ttm)) else 0.0, float(forecast_eps) * downside_ratio)
        forecast_low_eps = low_cand if math.isfinite(low_cand) else None
        upside = 1.0
        if signal_count >= 2:
            upside += 0.10
        if is_cyclical and revenue_avg_yoy is not None and revenue_avg_yoy >= 80:
            upside += 0.10
        if qoq_growth_pct is not None and qoq_growth_pct >= 50:
            upside += 0.08
        high_cand = float(forecast_eps) * min(upside, 1.30)
        forecast_high_eps = high_cand if math.isfinite(high_cand) else float(forecast_eps)
        if signal_count >= 4 and yoys:
            forecast_confidence = "medium"
        elif signal_count >= 2:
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
    if not reported.empty:
        for _, r in reported.tail(8).iterrows():
            r_eps = _finite_float(r["eps"])
            if r_eps is None:
                continue
            recent_eps.append(
                {
                    "date": r["date"].strftime("%Y-%m-%d"),
                    "eps": r_eps,
                    "year": int(r["year"]) if pd.notna(r.get("year")) else None,
                    "quarter": int(r["quarter"]) if pd.notna(r.get("quarter")) else None,
                }
            )

    scenario_defs = [
        ("base", "自動推薦", forecast_eps, forecast_method, forecast_confidence, target_period, True),
        ("consensus", "法人共識", consensus.get("median_eps") if consensus else None, "analyst_consensus", consensus.get("confidence") if consensus else "reference_only", str(consensus.get("target_period")) if consensus else "", False),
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
        "forecast_method": forecast_method,
        "target_period": target_period,
        "consensus": consensus,
        "forecast_scenarios": forecast_scenarios,
        "future_quarters": _next_quarters(recent_eps, forecast_eps, fallback_year=as_of.year),
        "recent_quarters": recent_eps,
    }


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
) -> list[dict[str, Any]]:
    """Pure, zero-DB valuation scoring kernel shared by rebuild_valuation_snapshot and evaluate_valuation_pit."""
    empty_eps_df = pd.DataFrame()
    snap_rows: list[dict[str, Any]] = []
    ts_now = now_s or datetime.now().isoformat(timespec="seconds")
    inputs: dict[str, dict[str, Any]] = {}
    precise_peers: dict[str, list[float]] = {}
    industry_peers: dict[str, list[float]] = {}
    precise_ps: dict[str, list[float]] = {}
    industry_ps: dict[str, list[float]] = {}

    for sid in sorted(all_sids):
        valid_pe = pe_by_sid.get(sid, [])
        current_close = close_map.get(sid)
        meta = stock_meta.get(sid) or {"name": "", "industry": "", "precise_group": ""}
        est = estimate_eps(
            None,
            sid,
            as_of,
            prefetched_eps=eps_by_sid.get(sid, empty_eps_df),
            prefetched_rev_yoys=rev_yoys_by_sid.get(sid, []),
            prefetched_consensus=consensus_by_sid.get(sid),
            has_prefetched_consensus=True,
            prefetched_group=meta["precise_group"],
        )
        inputs[sid] = {
            "valid_pe": valid_pe,
            "months_covered": len(valid_pe),
            "current_close": current_close,
            "est": est,
            "meta": meta,
            "revenue": revenue_map.get(sid),
            "shares": capital_map.get(sid),
        }
        forecast_eps = est.get("forecast_eps")
        if current_close and forecast_eps and float(forecast_eps) > 0:
            peer_pe = float(current_close) / float(forecast_eps)
            if 0 < peer_pe < 200:
                if meta["precise_group"]:
                    precise_peers.setdefault(meta["precise_group"], []).append(peer_pe)
                if meta["industry"]:
                    industry_peers.setdefault(meta["industry"], []).append(peer_pe)
        revenue = revenue_map.get(sid)
        shares = capital_map.get(sid)
        if current_close and revenue and shares:
            ps = float(current_close) * float(shares) / float(revenue)
            if 0 < ps < 200:
                if meta["precise_group"]:
                    precise_ps.setdefault(meta["precise_group"], []).append(ps)
                if meta["industry"]:
                    industry_ps.setdefault(meta["industry"], []).append(ps)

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

        status = "insufficient_peers"
        status_reason = "找不到足量可比公司"
        tier = "未知"
        pe_q: list[float | None] = [None] * 5
        price_b: list[float | None] = [None] * 5
        anchors: list[float] | None = None
        price_anchors: list[float] | None = None
        pe_pct = None
        cycle_tier = "未知"
        valuation_method = ""
        band_metric = ""
        band_source = ""
        peer_count = 0
        target_period = str(est.get("target_period") or "")

        if current_close is None:
            status = "no_price"
            status_reason = "缺少最新收盤價"
        elif forecast_eps is not None and float(forecast_eps) > 0:
            anchors = robust_six_anchors(valid_pe)
            if anchors:
                status = "ok_own_pe"
                status_reason = "使用自身近五年有效月均PE"
                valuation_method = "own_pe"
                band_metric = "pe"
                band_source = "own_history"
            else:
                precise_values = precise_peers.get(meta["precise_group"], []) if meta["precise_group"] else []
                industry_values = industry_peers.get(meta["industry"], []) if meta["industry"] else []
                anchors = robust_six_anchors(precise_values, MIN_PRECISE_PEERS, tail_limit=None)
                if anchors:
                    status = "ok_peer_pe"
                    status_reason = f"自身僅{months_covered}個有效月，改用精細族群前瞻PE"
                    valuation_method = "peer_pe"
                    band_metric = "pe"
                    band_source = "precise_group"
                    peer_count = len(precise_values)
                else:
                    anchors = robust_six_anchors(industry_values, MIN_INDUSTRY_PEERS, tail_limit=None)
                    if anchors:
                        status = "ok_peer_pe"
                        status_reason = f"精細族群不足，改用{meta['industry'] or '原產業'}前瞻PE"
                        valuation_method = "peer_pe"
                        band_metric = "pe"
                        band_source = "industry"
                        peer_count = len(industry_values)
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
        else:
            shares = item.get("shares")
            revenue = item.get("revenue")
            if not shares:
                status = "no_shares"
                status_reason = "缺少MOPS普通股數，無法計算P/S價格帶"
            elif not revenue:
                status = "no_eps"
                status_reason = "EPS非正且缺少近12月營收"
            else:
                precise_values = precise_ps.get(meta["precise_group"], []) if meta["precise_group"] else []
                industry_values = industry_ps.get(meta["industry"], []) if meta["industry"] else []
                anchors = robust_six_anchors(precise_values, MIN_PRECISE_PEERS, tail_limit=None)
                if anchors:
                    band_source = "precise_group"
                    peer_count = len(precise_values)
                else:
                    anchors = robust_six_anchors(industry_values, MIN_INDUSTRY_PEERS, tail_limit=None)
                    if anchors:
                        band_source = "industry"
                        peer_count = len(industry_values)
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

        if valid_price_anchors(price_anchors) and len(price_b) == 5:
            tier = _tier_from_price(float(current_close), price_b)
            if band_metric == "pe" and forecast_high_eps is not None and math.isfinite(float(forecast_high_eps)) and float(forecast_high_eps) > 0:
                cycle_bounds = [float(q) * float(forecast_high_eps) for q in pe_q]
                if all(math.isfinite(x) for x in cycle_bounds):
                    cycle_tier = _tier_from_price(float(current_close), cycle_bounds)
            if band_metric == "pe" and forecast_eps and math.isfinite(float(forecast_eps)) and float(forecast_eps) > 0:
                cur_pe = float(current_close) / float(forecast_eps)
                if math.isfinite(cur_pe):
                    pe_pct = _pe_percentile(cur_pe, valid_pe)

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
                "months_covered": months_covered,
                "status": status,
                "status_reason": status_reason,
                "valuation_method": valuation_method,
                "band_metric": band_metric,
                "target_period": target_period,
                "band_source": band_source,
                "anchor_values_json": json.dumps(anchors, ensure_ascii=False) if anchors else None,
                "price_anchors_json": json.dumps(price_anchors, ensure_ascii=False) if price_anchors else None,
                "peer_count": peer_count,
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

    eps_by_sid: dict[str, list[tuple[date, date, float]]] = {}
    for row in eps_all_rows:
        if not row or not row[0] or not row[1] or row[2] is None:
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
        try:
            y_int = int(y_raw) if y_raw is not None else q_date.year
            q_int = int(q_raw) if q_raw is not None else ((q_date.month - 1) // 3 + 1)
            if not (1 <= q_int <= 4):
                q_int = (q_date.month - 1) // 3 + 1
            avail_after = max(q_date, _quarter_available_after(y_int, q_int))
        except (TypeError, ValueError, OverflowError):
            continue
        eps_by_sid.setdefault(sid_str, []).append((avail_after, q_date, eps_val))
    for entries in eps_by_sid.values():
        entries.sort(key=lambda item: (item[0], item[1]))

    pe_by_sid: dict[str, list[float]] = {}
    month_end_cache: dict[str, date] = {}
    for sid, month_list in monthly_by_sid.items():
        q_entries = eps_by_sid.get(sid)
        if not q_entries:
            continue
        q_len = len(q_entries)
        q_ptr = 0
        available_by_qdate: list[tuple[date, float]] = []
        valid_pes: list[float] = []
        for ym, close_avg in month_list:
            month_end = month_end_cache.get(ym)
            if month_end is None:
                try:
                    month_end = _month_end_date(ym)
                except (TypeError, ValueError, OverflowError):
                    continue
                month_end_cache[ym] = month_end
            added = False
            while q_ptr < q_len and q_entries[q_ptr][0] <= month_end:
                available_by_qdate.append((q_entries[q_ptr][1], q_entries[q_ptr][2]))
                q_ptr += 1
                added = True
            if added and len(available_by_qdate) > 1:
                available_by_qdate.sort(key=lambda item: item[0])
            if not available_by_qdate:
                continue
            ttm = sum(val for _, val in available_by_qdate[-4:])
            if ttm > 0:
                pe = close_avg / ttm
                if math.isfinite(pe) and 0 < pe < 200:
                    valid_pes.append(float(pe))
        if valid_pes:
            pe_by_sid[sid] = valid_pes[-60:]
    return pe_by_sid


def evaluate_valuation_pit(
    db: Session,
    as_of: date | datetime | str,
    stock_ids: list[str] | None = None,
    group_map: dict[str, str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Compute point-in-time valuations strictly in memory with ZERO SQLite writes or DDL.

    Enforces:
      - monthly_pe.ym < as_of.strftime('%Y-%m') (or in-memory PIT monthly P/E fallback)
      - stock_capital_snapshot.date <= as_of
      - monthly_revenue statutory filing lag: max(date, 10th of next month) <= as_of
      - quarterly_eps statutory filing lag via _quarter_available_after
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
        close_map = {}
        for r in close_rows:
            if not r or not r[0] or r[1] is None:
                continue
            c_val = _finite_float(r[1])
            if c_val is not None and c_val > 0.0:
                close_map[str(r[0])] = c_val

    theme_groups: dict[str, str] = {}
    if group_map is not None:
        theme_source = "injected_group_map"
        theme_groups = {str(k): str(v or "").strip() for k, v in group_map.items()}
    elif _table_columns(db, "stock_theme_cache"):
        theme_source = "stock_theme_cache"
        t_rows = db.execute(text("SELECT stock_id, precise_group FROM stock_theme_cache")).fetchall()
        theme_groups = {str(r[0]): str(r[1] or "").strip() for r in t_rows if r and r[0]}
    else:
        theme_source = "none"

    stock_meta: dict[str, dict[str, str]] = {}
    if _table_columns(db, "stock_basic"):
        s_rows = db.execute(text("SELECT stock_id, name, industry FROM stock_basic")).fetchall()
        for r in s_rows:
            if r and r[0]:
                sid = str(r[0])
                stock_meta[sid] = {
                    "name": str(r[1] or ""),
                    "industry": str(r[2] or ""),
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
        eps_all_rows = db.execute(
            text(
                f"""
                SELECT stock_id, date, eps_basic, {diluted_expr}, {year_expr}, {quarter_expr}, {source_expr}
                FROM quarterly_eps
                WHERE date <= :d AND eps_basic IS NOT NULL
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
            if not eps_all_df.empty:
                dates_col = eps_all_df["date"].tolist()
                years_col = eps_all_df["year"].tolist()
                quarters_col = eps_all_df["quarter"].tolist()
                keep_mask_pit: list[bool] = []
                avail_after_list: list[date] = []
                for d_ts, y_val, q_val in zip(dates_col, years_col, quarters_col):
                    q_d = d_ts.date()
                    try:
                        y_int = int(y_val) if pd.notna(y_val) else q_d.year
                        q_int = int(q_val) if pd.notna(q_val) else ((q_d.month - 1) // 3 + 1)
                        if not (1 <= q_int <= 4):
                            q_int = (q_d.month - 1) // 3 + 1
                        avail_after_list.append(max(q_d, _quarter_available_after(y_int, q_int)))
                        keep_mask_pit.append(True)
                    except (TypeError, ValueError, OverflowError):
                        keep_mask_pit.append(False)
                if avail_after_list:
                    eps_all_df = eps_all_df.loc[keep_mask_pit].copy()
                    eps_all_df["avail_after"] = avail_after_list
                    for sid_key, grp in eps_all_df.groupby("stock_id", sort=False):
                        eps_by_sid[str(sid_key)] = grp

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
            pe_df["pe"] = pd.to_numeric(pe_df["pe"], errors="coerce")
            pe_df = pe_df.dropna(subset=["pe"])
            pe_df = pe_df[(pe_df["pe"] > 0) & (pe_df["pe"] < 200)].sort_values(["stock_id", "ym"])
            for sid_key, grp in pe_df.groupby("stock_id", sort=False):
                pe_by_sid[str(sid_key)] = [
                    float(x) for x in grp["pe"].tail(60).tolist() if math.isfinite(float(x))
                ]
    if kline_cols and eps_all_rows:
        if not pe_by_sid:
            pe_by_sid = _compute_monthly_pe_pit_in_memory(
                db,
                as_of_d,
                eps_all_rows,
                years=5,
                has_kline_volume=has_vol,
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
        eligible_by_sid: dict[str, list[tuple[date, int, int, Any, Any]]] = {}
        for r in rev_rows:
            if not r or not r[0] or r[1] is None:
                continue
            sid = str(r[0])
            try:
                d_obj = _to_date(r[1])
            except (TypeError, ValueError):
                continue
            try:
                y_int = int(r[3]) if r[3] is not None else d_obj.year
                m_int = int(r[4]) if r[4] is not None else d_obj.month
                if not (1 <= m_int <= 12):
                    m_int = d_obj.month
                avail_rev = max(d_obj, _monthly_revenue_available_after(y_int, m_int))
            except (TypeError, ValueError, OverflowError):
                continue
            if avail_rev > as_of_d:
                continue
            eligible_by_sid.setdefault(sid, []).append((d_obj, y_int, m_int, r[2], r[5]))

        for sid, entries in eligible_by_sid.items():
            entries.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)
            yoys_sid: list[float] = []
            for entry in entries[:3]:
                yoy_raw = entry[4]
                if yoy_raw is not None:
                    try:
                        yoy_f = float(yoy_raw)
                    except (TypeError, ValueError):
                        continue
                    if math.isfinite(yoy_f):
                        yoys_sid.append(yoy_f)
            if yoys_sid:
                rev_yoys_by_sid[sid] = yoys_sid

            pos_revs: list[float] = []
            for entry in entries:
                rev_raw = entry[3]
                if rev_raw is not None:
                    try:
                        rev_f = float(rev_raw)
                    except (TypeError, ValueError):
                        continue
                    if math.isfinite(rev_f) and rev_f > 0:
                        pos_revs.append(rev_f)
                        if len(pos_revs) >= 12:
                            break
            if len(pos_revs) == 12:
                # MOPS monthly revenue is reported in NT$ thousands; market cap is in NT$.
                rev_total = sum(pos_revs) * 1000.0
                if math.isfinite(rev_total) and rev_total > 0:
                    revenue_map[sid] = rev_total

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
            diluted = r[2]
            issued = r[1]
            chosen = None
            if diluted is not None:
                try:
                    d_val = float(diluted)
                    if math.isfinite(d_val) and d_val > 0:
                        chosen = d_val
                except (TypeError, ValueError):
                    pass
            if chosen is None and issued is not None:
                try:
                    i_val = float(issued)
                    if math.isfinite(i_val) and i_val > 0:
                        chosen = i_val
                except (TypeError, ValueError):
                    pass
            if chosen is not None:
                capital_map[str(r[0])] = chosen

    consensus_by_sid: dict[str, dict[str, Any]] = {}
    if _table_columns(db, "forward_eps_estimate"):
        try:
            consensus_by_sid = approved_consensus_map(db, as_of_d)
        except Exception:
            consensus_by_sid = {}

    requested_set = (
        {str(s).strip() for s in stock_ids if str(s).strip()}
        if stock_ids is not None
        else None
    )
    all_sids = set(pe_by_sid) | set(close_map) | set(stock_meta)
    if requested_set is not None:
        all_sids |= requested_set
    for sid in all_sids:
        if sid not in stock_meta and sid in theme_groups:
            stock_meta[sid] = {"name": "", "industry": "", "precise_group": theme_groups[sid]}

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
    )

    def _parse_json_floats(raw: Any) -> list[float]:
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

    out: dict[str, dict[str, Any]] = {}
    for row in records:
        sid = str(row["stock_id"])
        if requested_set is not None and sid not in requested_set:
            continue
        close = _safe_finite_float(row.get("current_close"))
        feps = _safe_finite_float(row.get("forecast_eps"))
        raw_fpe = (
            close / feps
            if close is not None and feps is not None and feps > 0.0
            else None
        )
        forward_pe = raw_fpe if (raw_fpe is not None and math.isfinite(raw_fpe)) else None
        anchor_values = _parse_json_floats(row.get("anchor_values_json"))
        anchor_prices = _parse_json_floats(row.get("price_anchors_json"))
        b2 = _safe_finite_float(row.get("price_b2"))
        b3 = _safe_finite_float(row.get("price_b3"))
        raw_fair = (b2 / 2.0 + b3 / 2.0) if (b2 is not None and b3 is not None) else None
        fair_price = (
            round(raw_fair, 2)
            if raw_fair is not None and math.isfinite(raw_fair)
            else None
        )
        enriched = {
            **row,
            "valuation_tier": row["tier"],
            "tier_rank": TIER_RANK.get(str(row["tier"] or ""), None),
            "forward_eps": feps,
            "current_price": close,
            "forward_pe": forward_pe,
            "current_pe": forward_pe,
            "anchor_values": anchor_values,
            "anchor_prices": anchor_prices,
            "price_anchors": anchor_prices,
            "fair_price": fair_price,
            "theme_source": theme_source,
        }
        out[sid] = enriched
    return out


def rebuild_valuation_snapshot(db: Session, as_of: date | None = None) -> dict[str, Any]:
    ensure_valuation_tables(db)
    _ensure_theme_cache_table(db)
    as_of = as_of or date.today()
    sync_curated_valuation_inputs(db)

    pe_rows = db.execute(
        text(
            """
            SELECT stock_id, ym, pe
            FROM monthly_pe
            WHERE pe IS NOT NULL AND pe > 0 AND pe < 200
            ORDER BY stock_id, ym
            """
        )
    ).fetchall()
    pe_df = pd.DataFrame(pe_rows, columns=["stock_id", "ym", "pe"])
    if pe_df.empty:
        build_monthly_pe(db, years=5)
        pe_rows = db.execute(
            text(
                """
                SELECT stock_id, ym, pe FROM monthly_pe
                WHERE pe IS NOT NULL AND pe > 0 AND pe < 200
                """
            )
        ).fetchall()
        pe_df = pd.DataFrame(pe_rows, columns=["stock_id", "ym", "pe"])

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
        {"d": as_of.isoformat()},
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
            SELECT s.stock_id, s.name, s.industry, COALESCE(t.precise_group, '')
            FROM stock_basic s LEFT JOIN stock_theme_cache t ON t.stock_id=s.stock_id
            """
        )
    ).fetchall()
    stock_meta = {
        str(r[0]): {"name": str(r[1] or ""), "industry": str(r[2] or ""), "precise_group": str(r[3] or "")}
        for r in stock_rows if r and r[0]
    }
    revenue_rows = db.execute(
        text(
            """
            SELECT stock_id, SUM(revenue) FROM (
              SELECT stock_id, revenue,
                     ROW_NUMBER() OVER (PARTITION BY stock_id ORDER BY date DESC) AS rn
              FROM monthly_revenue
              WHERE date<=:d AND revenue IS NOT NULL
                AND typeof(revenue) IN ('integer', 'real')
                AND revenue > 0 AND revenue < 9e999
            ) x WHERE rn<=12 GROUP BY stock_id HAVING COUNT(*) = 12
            """
        ),
        {"d": as_of.isoformat()},
    ).fetchall()
    # MOPS monthly revenue is reported in NT$ thousands; market cap is in NT$.
    revenue_map: dict[str, float] = {}
    for r in revenue_rows:
        if not r or not r[0]:
            continue
        rev_val = _safe_finite_float(r[1])
        if rev_val is not None and rev_val > 0.0:
            scaled = rev_val * 1000.0
            if math.isfinite(scaled):
                revenue_map[str(r[0])] = scaled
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
        {"d": as_of.isoformat()},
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

    # Pre-group monthly P/E, quarterly EPS, recent 3-month revenue YoY, and consensus once.
    pe_by_sid: dict[str, list[float]] = {}
    if not pe_df.empty:
        pe_df = pe_df.copy()
        pe_df["stock_id"] = pe_df["stock_id"].astype(str)
        pe_df["pe"] = pd.to_numeric(pe_df["pe"], errors="coerce")
        pe_df = pe_df.dropna(subset=["pe"])
        pe_df = pe_df[(pe_df["pe"] > 0) & (pe_df["pe"] < 200)].sort_values(["stock_id", "ym"])
        for sid_key, grp in pe_df.groupby("stock_id", sort=False):
            pe_by_sid[str(sid_key)] = [float(x) for x in grp["pe"].tail(60).tolist() if math.isfinite(float(x))]

    eps_all_rows = db.execute(
        text(
            """
            SELECT stock_id, date, eps_basic, eps_diluted, year, quarter, source
            FROM quarterly_eps
            WHERE date <= :d
            ORDER BY stock_id, date
            """
        ),
        {"d": as_of.isoformat()},
    ).fetchall()
    eps_by_sid: dict[str, pd.DataFrame] = {}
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
        if not eps_all_df.empty:
            dates_col = eps_all_df["date"].tolist()
            years_col = eps_all_df["year"].tolist()
            quarters_col = eps_all_df["quarter"].tolist()
            keep_mask_rec: list[bool] = []
            avail_after_rec: list[date] = []
            for d, y, q in zip(dates_col, years_col, quarters_col):
                try:
                    y_i = int(y) if pd.notna(y) else d.year
                    q_i = int(q) if pd.notna(q) else ((d.month - 1) // 3 + 1)
                    avail_after_rec.append(_quarter_available_after(y_i, q_i))
                    keep_mask_rec.append(True)
                except (TypeError, ValueError, OverflowError):
                    keep_mask_rec.append(False)
            if avail_after_rec:
                eps_all_df = eps_all_df.loc[keep_mask_rec].copy()
                eps_all_df["avail_after"] = avail_after_rec
                for sid_key, grp in eps_all_df.groupby("stock_id", sort=False):
                    eps_by_sid[str(sid_key)] = grp

    rev_yoy_rows = db.execute(
        text(
            """
            SELECT stock_id, yoy_pct FROM (
              SELECT stock_id, yoy_pct,
                     ROW_NUMBER() OVER (PARTITION BY stock_id ORDER BY date DESC) AS rn
              FROM monthly_revenue
              WHERE date <= :d
            ) x
            WHERE rn <= 3
            ORDER BY stock_id, rn
            """
        ),
        {"d": as_of.isoformat()},
    ).fetchall()
    rev_yoys_by_sid: dict[str, list[float]] = {}
    for sid_raw, yoy_raw in rev_yoy_rows:
        if sid_raw and yoy_raw is not None:
            yoy_f = _safe_finite_float(yoy_raw)
            if yoy_f is not None:
                rev_yoys_by_sid.setdefault(str(sid_raw), []).append(yoy_f)

    consensus_by_sid = approved_consensus_map(db, as_of)
    all_sids = set(pe_by_sid) | set(close_map) | set(stock_meta)
    snap_rows = _compute_valuation_records(
        all_sids=all_sids,
        as_of=as_of,
        close_map=close_map,
        stock_meta=stock_meta,
        pe_by_sid=pe_by_sid,
        eps_by_sid=eps_by_sid,
        rev_yoys_by_sid=rev_yoys_by_sid,
        revenue_map=revenue_map,
        capital_map=capital_map,
        consensus_by_sid=consensus_by_sid,
    )

    sql = """
    INSERT INTO valuation_snapshot(
      stock_id, as_of, forecast_eps, forecast_method, forecast_low_eps, forecast_high_eps,
      forecast_confidence, forecast_signal_count, ttm_eps, annual_eps_est,
      pe_q1, pe_q2, pe_q3, pe_q4, pe_q5,
      price_b1, price_b2, price_b3, price_b4, price_b5,
      current_close, tier, cycle_tier, eps_grade, pe_percentile, months_covered, status,
      valuation_method, band_metric, target_period, band_source, anchor_values_json,
      price_anchors_json, peer_count, status_reason, updated_at
    ) VALUES(
      :stock_id, :as_of, :forecast_eps, :forecast_method, :forecast_low_eps, :forecast_high_eps,
      :forecast_confidence, :forecast_signal_count, :ttm_eps, :annual_eps_est,
      :pe_q1, :pe_q2, :pe_q3, :pe_q4, :pe_q5,
      :price_b1, :price_b2, :price_b3, :price_b4, :price_b5,
      :current_close, :tier, :cycle_tier, :eps_grade, :pe_percentile, :months_covered, :status,
      :valuation_method, :band_metric, :target_period, :band_source, :anchor_values_json,
      :price_anchors_json, :peer_count, :status_reason, :updated_at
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
      months_covered=excluded.months_covered,
      status=excluded.status,
      valuation_method=excluded.valuation_method, band_metric=excluded.band_metric,
      target_period=excluded.target_period, band_source=excluded.band_source,
      anchor_values_json=excluded.anchor_values_json,
      price_anchors_json=excluded.price_anchors_json,
      peer_count=excluded.peer_count, status_reason=excluded.status_reason,
      updated_at=excluded.updated_at
    """
    written = upsert_many(db, sql, snap_rows)
    status_counts: dict[str, int] = {}
    for row in snap_rows:
        status_counts[row["status"]] = status_counts.get(row["status"], 0) + 1
    return {"stocks": len(snap_rows), "rows_upserted": written, "as_of": str(as_of), "status_counts": status_counts}


def get_valuation(db: Session, stock_id: str, as_of: date | None = None) -> dict[str, Any]:
    as_of = as_of or date.today()
    row = db.execute(
        text("SELECT * FROM valuation_snapshot WHERE stock_id=:sid"),
        {"sid": stock_id},
    ).fetchone()
    name_row = db.execute(
        text("SELECT name, industry FROM stock_basic WHERE stock_id=:sid"),
        {"sid": stock_id},
    ).fetchone()
    est = estimate_eps(db, stock_id, as_of)

    pe_hist = db.execute(
        text(
            """
            SELECT ym, pe, close_avg, ttm_eps
            FROM monthly_pe
            WHERE stock_id=:sid AND pe IS NOT NULL AND pe > 0
            ORDER BY ym DESC LIMIT 60
            """
        ),
        {"sid": stock_id},
    ).fetchall()

    rev_hist = db.execute(
        text(
            """
            SELECT date, revenue, yoy_pct FROM monthly_revenue
            WHERE stock_id=:sid ORDER BY date DESC LIMIT 12
            """
        ),
        {"sid": stock_id},
    ).fetchall()

    snap = {}
    if row:
        cols = row._mapping.keys()
        snap = _sanitize_row_floats({k: row._mapping[k] for k in cols})
        eps = _safe_finite_float(snap.get("annual_eps_est"))
        if eps is None:
            eps = _safe_finite_float(snap.get("forecast_eps"))
        close_f = _safe_finite_float(snap.get("current_close"))
        raw_pe = (close_f / eps) if (close_f is not None and eps is not None and eps > 0.0) else None
        snap["current_pe"] = raw_pe if (raw_pe is not None and math.isfinite(raw_pe)) else None
        snap["tier_rank"] = TIER_RANK.get(str(snap.get("tier") or ""), None)

    def parse_list(value: Any) -> list[float]:
        try:
            parsed = json.loads(str(value or "[]"))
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

    band_anchors = parse_list(snap.get("anchor_values_json"))
    price_anchors = parse_list(snap.get("price_anchors_json"))

    pe_quantiles = [_safe_finite_float(snap.get(f"pe_q{i}")) for i in range(1, 6)]
    scenario_valuations = []
    close = _safe_finite_float(snap.get("current_close"))
    if snap.get("band_metric") == "pe" and len(band_anchors) == 6:
        metric_boundaries = band_anchors[1:]
        for scenario in est.get("forecast_scenarios") or []:
            eps_value = _safe_finite_float(scenario.get("eps"))
            if eps_value is None or eps_value <= 0.0:
                continue
            raw_bounds = [q * eps_value for q in metric_boundaries]
            if not all(math.isfinite(b) for b in raw_bounds):
                continue
            scenario_bounds = [round(b, 2) for b in raw_bounds]
            sc_pe = (close / eps_value) if close is not None else None
            if sc_pe is not None and not math.isfinite(sc_pe):
                sc_pe = None
            scenario_valuations.append(
                {
                    **scenario,
                    "band_metric": "pe",
                    "metric_anchors": band_anchors,
                    "metric_boundaries": metric_boundaries,
                    "price_bounds": scenario_bounds,
                    "tier": _tier_from_price(close, scenario_bounds) if close is not None else "未知",
                    "current_pe": sc_pe,
                }
            )
    elif snap.get("band_metric") == "ps" and len(band_anchors) == 6 and len(price_anchors) == 6:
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
                "price_bounds": price_anchors[1:],
                "tier": snap.get("tier") or "未知",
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

    theme_row = db.execute(
        text(
            """
            SELECT precise_group, hot_tags, updated_at, industry
            FROM stock_theme_cache
            WHERE stock_id=:sid
            """
        ),
        {"sid": stock_id},
    ).fetchone()
    hot_tags: list[str] = []
    if theme_row:
        try:
            tags = json.loads(str(theme_row[1] or "[]"))
            if isinstance(tags, list):
                hot_tags = [str(x).strip() for x in tags if str(x).strip()]
        except Exception:
            hot_tags = []

    return {
        "stock_id": stock_id,
        "name": str(name_row[0]) if name_row else "",
        "industry": str(theme_row[3] or "") if theme_row and theme_row[3] else (str(name_row[1]) if name_row and name_row[1] else ""),
        "precise_group": str(theme_row[0] or "") if theme_row else "",
        "hot_tags": hot_tags,
        "theme_updated_at": str(theme_row[2] or "") if theme_row else "",
        "as_of": str(as_of),
        "snapshot": snap,
        "estimates": est,
        "pe_history": [
            {
                "ym": r[0],
                "pe": _safe_finite_float(r[1]),
                "close_avg": _safe_finite_float(r[2]),
                "ttm_eps": _safe_finite_float(r[3]),
            }
            for r in pe_hist
        ],
        "revenue_history": [
            {
                "date": r[0],
                "revenue": _safe_finite_float(r[1]),
                "yoy_pct": _safe_finite_float(r[2]),
            }
            for r in rev_hist
        ],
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
            "precise_group": str(theme_row[0] or "") if theme_row else "",
            "industry": str(theme_row[3] or "") if theme_row and theme_row[3] else (str(name_row[1]) if name_row and name_row[1] else ""),
        },
        "capital": latest_capital(db, stock_id),
        "catalyst_scenarios": catalyst_scenarios(db, stock_id),
    }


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
) -> list[dict[str, Any]]:
    _ensure_theme_cache_table(db)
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
    if q:
        clauses.append(
            """
            (
              v.stock_id LIKE :kw OR COALESCE(s.name,'') LIKE :kw
              OR COALESCE(s.industry,'') LIKE :kw
              OR COALESCE(stc.precise_group,'') LIKE :kw
              OR COALESCE(stc.hot_tags,'') LIKE :kw
            )
            """
        )
        params["kw"] = f"%{q.strip()}%"
    if stock_ids:
        ids = [s.strip() for s in stock_ids.split(",") if s.strip()]
        if ids:
            placeholders = ",".join(f":sid{i}" for i in range(len(ids)))
            clauses.append(f"v.stock_id IN ({placeholders})")
            for i, sid in enumerate(ids):
                params[f"sid{i}"] = sid

    order_exprs = {
        "stock_id": "CAST(v.stock_id AS INTEGER)",
        "name": "s.name",
        "annual_eps_est": "v.annual_eps_est",
        "forecast_eps": "v.forecast_eps",
        "current_pe": "current_pe",
        "pe": "current_pe",
        "pe_percentile": "v.pe_percentile",
        "current_close": "v.current_close",
        "tier": "tier_rank",
        "tier_rank": "tier_rank",
        "months_covered": "v.months_covered",
        "updated_at": "v.updated_at",
    }
    order_expr = order_exprs.get(sort, "v.annual_eps_est")
    direction_sql = "ASC" if str(direction).lower() == "asc" else "DESC"
    sql = f"""
    SELECT
      v.*,
      s.name,
      COALESCE(stc.industry, s.industry) AS industry,
      stc.precise_group,
      COALESCE(stc.hot_tags, '[]') AS hot_tags,
      stc.updated_at AS theme_updated_at,
      CASE
        WHEN typeof(v.current_close) IN ('integer', 'real')
         AND typeof(v.annual_eps_est) IN ('integer', 'real')
         AND v.current_close < 9e999 AND v.current_close > -9e999
         AND v.annual_eps_est > 0 AND v.annual_eps_est < 9e999
         AND (v.current_close / v.annual_eps_est) < 9e999
         AND (v.current_close / v.annual_eps_est) > -9e999
        THEN v.current_close / v.annual_eps_est
        ELSE NULL
      END AS current_pe,
      CASE v.tier
        WHEN '特價' THEN 0
        WHEN '便宜' THEN 1
        WHEN '合理' THEN 2
        WHEN '偏高' THEN 3
        WHEN '昂貴' THEN 4
        WHEN '瘋狂' THEN 5
        ELSE 99
      END AS tier_rank
    FROM valuation_snapshot v
    LEFT JOIN stock_basic s ON s.stock_id = v.stock_id
    LEFT JOIN stock_theme_cache stc ON stc.stock_id = v.stock_id
    WHERE {' AND '.join(clauses)}
    ORDER BY {order_expr} {direction_sql} NULLS LAST, CAST(v.stock_id AS INTEGER) ASC
    LIMIT :lim OFFSET :off
    """
    rows = db.execute(text(sql), params).fetchall()
    out = []
    for r in rows:
        import json

        m = _sanitize_row_floats(dict(r._mapping))
        try:
            tags = json.loads(str(m.get("hot_tags") or "[]"))
            if not isinstance(tags, list):
                tags = []
        except Exception:
            tags = []
        m["hot_tags"] = [str(x).strip() for x in tags if str(x).strip()]
        if m.get("precise_group") is None:
            m["precise_group"] = ""
        out.append(m)
    return out


def valuation_detail_index(db: Session, quarters: int = 8) -> dict[str, Any]:
    """Compact all-market EPS history for the static valuation board.

    The full valuation list already contains snapshot metrics. Keeping just the
    recent reported quarters in one index lets every valuation card render an
    EPS chart without exporting thousands of per-stock valuation files.
    """
    q_limit = max(4, min(int(quarters or 8), 12))
    rows = db.execute(
        text(
            """
            SELECT stock_id, date, eps_basic, year, quarter
            FROM quarterly_eps
            WHERE eps_basic IS NOT NULL
            ORDER BY stock_id, date DESC
            """
        )
    ).fetchall()
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        sid = str(row[0] or "")
        if not sid or len(grouped.get(sid, [])) >= q_limit:
            continue
        eps = _safe_finite_float(row[2])
        if eps is None:
            continue
        grouped.setdefault(sid, []).append(
            {
                "date": str(row[1]),
                "eps": eps,
                "year": _safe_int(row[3]),
                "quarter": _safe_int(row[4]),
            }
        )
    items = [
        {"stock_id": sid, "recent_quarters": list(reversed(values))}
        for sid, values in sorted(grouped.items())
    ]
    return {"count": len(items), "quarters": q_limit, "items": items}
