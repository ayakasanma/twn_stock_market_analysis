# backend/services/valuation_engine.py - EPS 預估與六階估值
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

import numpy as np
import pandas as pd
from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.services.bulk_write import upsert_many
from backend.services.db_migrations import ensure_valuation_tables

TIERS = ["特價", "便宜", "合理", "偏高", "昂貴", "瘋狂"]
TIER_RANK = {tier: i for i, tier in enumerate(TIERS)}
EPS_GRADES = [
    (25.0, "S"),
    (17.0, "AA"),
    (13.0, "A"),
    (10.0, "B"),
]
MIN_PE_MONTHS = 24
DEFAULT_FORECAST_METHOD = "ttm"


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


def _pe_percentile(current_pe: float, pe_series: list[float]) -> float | None:
    if not pe_series or current_pe <= 0:
        return None
    arr = np.array(pe_series, dtype=float)
    return float((arr <= current_pe).sum() / len(arr) * 100.0)


def _load_eps_series(db: Session, stock_id: str, as_of: date) -> pd.DataFrame:
    rows = db.execute(
        text(
            """
            SELECT date, eps_basic, eps_diluted, year, quarter, source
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
    df["date"] = pd.to_datetime(df["date"])
    df["eps"] = pd.to_numeric(df["eps_basic"], errors="coerce")
    return df.dropna(subset=["eps"])


def _ttm_eps_at(df: pd.DataFrame, on_date: date) -> float | None:
    if df.empty:
        return None
    avail = df[df["date"] <= pd.Timestamp(on_date)]
    if avail.empty:
        return None
    avail = avail.copy()
    avail["avail_after"] = avail.apply(
        lambda r: _quarter_available_after(
            int(r["year"]) if pd.notna(r.get("year")) else r["date"].year,
            int(r["quarter"]) if pd.notna(r.get("quarter")) else ((r["date"].month - 1) // 3 + 1),
        ),
        axis=1,
    )
    avail = avail[avail["avail_after"] <= on_date]
    if avail.empty:
        return None
    tail = avail.sort_values("date").tail(4)
    if len(tail) < 1:
        return None
    return float(tail["eps"].sum()) if len(tail) >= 1 else None


def build_monthly_pe(db: Session, years: int = 5) -> dict[str, Any]:
    ensure_valuation_tables(db)
    end = date.today()
    start = end - timedelta(days=365 * years + 60)

    k_rows = db.execute(
        text(
            """
            SELECT stock_id, date, close
            FROM kline_technical
            WHERE date BETWEEN :sd AND :ed
            ORDER BY stock_id, date
            """
        ),
        {"sd": str(start), "ed": str(end)},
    ).fetchall()
    if not k_rows:
        return {"rows_upserted": 0, "note": "no kline data"}

    kdf = pd.DataFrame(k_rows, columns=["stock_id", "date", "close"])
    kdf["stock_id"] = kdf["stock_id"].astype(str)
    kdf["date"] = pd.to_datetime(kdf["date"])
    kdf["close"] = pd.to_numeric(kdf["close"], errors="coerce")
    kdf["ym"] = kdf["date"].dt.to_period("M").astype(str)

    monthly = (
        kdf.groupby(["stock_id", "ym"], as_index=False)["close"]
        .mean()
        .rename(columns={"close": "close_avg"})
    )

    eps_rows = db.execute(
        text(
            """
            SELECT stock_id, date, eps_basic, year, quarter
            FROM quarterly_eps
            ORDER BY stock_id, date
            """
        )
    ).fetchall()
    eps_df = pd.DataFrame(
        eps_rows, columns=["stock_id", "date", "eps_basic", "year", "quarter"]
    )
    if not eps_df.empty:
        eps_df["stock_id"] = eps_df["stock_id"].astype(str)
        eps_df["date"] = pd.to_datetime(eps_df["date"])
        eps_df["eps"] = pd.to_numeric(eps_df["eps_basic"], errors="coerce")

    out_rows: list[dict[str, Any]] = []
    now_s = datetime.now().isoformat(timespec="seconds")
    for sid, mg in monthly.groupby("stock_id"):
        edf = eps_df[eps_df["stock_id"] == sid] if not eps_df.empty else pd.DataFrame()
        for _, row in mg.iterrows():
            ym = str(row["ym"])
            month_end = pd.Period(ym).to_timestamp(how="end").date()
            ttm = _ttm_eps_at(edf, month_end) if not edf.empty else None
            pe = None
            if ttm is not None and ttm > 0:
                pe = float(row["close_avg"]) / ttm
            out_rows.append(
                {
                    "ym": ym,
                    "stock_id": sid,
                    "close_avg": float(row["close_avg"]),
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
    return {"rows_upserted": written, "stocks": monthly["stock_id"].nunique()}


def estimate_eps(db: Session, stock_id: str, as_of: date | None = None) -> dict[str, Any]:
    as_of = as_of or date.today()
    edf = _load_eps_series(db, stock_id, as_of)
    ttm = _ttm_eps_at(edf, as_of)

    ytd_annualized = None
    if not edf.empty:
        cur_year = as_of.year
        ytd = edf[(edf["date"].dt.year == cur_year) & (edf["date"] <= pd.Timestamp(as_of))]
        if not ytd.empty:
            ytd_sum = float(ytd["eps"].sum())
            n_q = len(ytd)
            if n_q > 0:
                ytd_annualized = ytd_sum / n_q * 4.0

    revenue_adjusted = None
    rev_rows = db.execute(
        text(
            """
            SELECT yoy_pct FROM monthly_revenue
            WHERE stock_id=:sid AND date<=:d
            ORDER BY date DESC LIMIT 3
            """
        ),
        {"sid": stock_id, "d": str(as_of)},
    ).fetchall()
    yoys = [float(r[0]) for r in rev_rows if r and r[0] is not None]
    if ttm is not None and yoys:
        avg_yoy = sum(yoys) / len(yoys)
        revenue_adjusted = ttm * (1.0 + (avg_yoy / 100.0) * 0.5)

    forecast_eps = ttm
    forecast_method = DEFAULT_FORECAST_METHOD
    if forecast_eps is None and ytd_annualized is not None:
        forecast_eps = ytd_annualized
        forecast_method = "ytd_annualized"
    elif forecast_eps is None and revenue_adjusted is not None:
        forecast_eps = revenue_adjusted
        forecast_method = "revenue_adjusted"

    recent_eps = []
    if not edf.empty:
        tail = edf.sort_values("date").tail(8)
        for _, r in tail.iterrows():
            recent_eps.append(
                {
                    "date": r["date"].strftime("%Y-%m-%d"),
                    "eps": float(r["eps"]),
                    "year": int(r["year"]) if pd.notna(r.get("year")) else None,
                    "quarter": int(r["quarter"]) if pd.notna(r.get("quarter")) else None,
                }
            )

    return {
        "stock_id": stock_id,
        "as_of": str(as_of),
        "ttm": ttm,
        "ytd_annualized": ytd_annualized,
        "revenue_adjusted": revenue_adjusted,
        "forecast_eps": forecast_eps,
        "forecast_method": forecast_method,
        "recent_quarters": recent_eps,
    }


def rebuild_valuation_snapshot(db: Session, as_of: date | None = None) -> dict[str, Any]:
    ensure_valuation_tables(db)
    as_of = as_of or date.today()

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

    close_rows = db.execute(
        text(
            """
            SELECT stock_id, close FROM kline_technical
            WHERE date = (SELECT MAX(date) FROM kline_technical WHERE date <= :d)
            """
        ),
        {"d": str(as_of)},
    ).fetchall()
    close_map = {str(r[0]): float(r[1]) for r in close_rows if r and r[1] is not None}

    name_rows = db.execute(text("SELECT stock_id, name FROM stock_basic")).fetchall()
    name_map = {str(r[0]): str(r[1] or "") for r in name_rows if r and r[0]}

    snap_rows: list[dict[str, Any]] = []
    now_s = datetime.now().isoformat(timespec="seconds")
    stocks_done = 0

    all_sids = set(pe_df["stock_id"].astype(str).unique()) | set(close_map.keys())
    for sid in all_sids:
        sid = str(sid)
        sub = pe_df[pe_df["stock_id"] == sid].sort_values("ym").tail(60)
        valid_pe = [float(x) for x in sub["pe"].tolist() if x and float(x) > 0]
        months_covered = len(valid_pe)
        current_close = close_map.get(sid)

        est = estimate_eps(db, sid, as_of)
        forecast_eps = est.get("forecast_eps")
        forecast_method = est.get("forecast_method", DEFAULT_FORECAST_METHOD)
        ttm = est.get("ttm")
        annual_eps = forecast_eps

        status = "ok"
        tier = "未知"
        pe_q = [None] * 5
        price_b = [None] * 5
        pe_pct = None

        if months_covered < MIN_PE_MONTHS:
            status = "insufficient_history"
        elif forecast_eps is None or forecast_eps <= 0:
            status = "no_eps"
        elif current_close is None:
            status = "no_price"
        else:
            arr = np.array(valid_pe, dtype=float)
            qs = np.quantile(arr, [1 / 6, 2 / 6, 3 / 6, 4 / 6, 5 / 6])
            pe_q = [float(x) for x in qs]
            price_b = [round(float(q) * float(forecast_eps), 2) for q in pe_q]
            tier = _tier_from_price(current_close, price_b)
            cur_pe = current_close / forecast_eps if forecast_eps > 0 else None
            if cur_pe:
                pe_pct = _pe_percentile(cur_pe, valid_pe)

        snap_rows.append(
            {
                "stock_id": sid,
                "as_of": str(as_of),
                "forecast_eps": forecast_eps,
                "forecast_method": forecast_method,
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
                "eps_grade": _eps_grade(annual_eps),
                "pe_percentile": pe_pct,
                "months_covered": months_covered,
                "status": status,
                "updated_at": now_s,
            }
        )
        stocks_done += 1

    sql = """
    INSERT INTO valuation_snapshot(
      stock_id, as_of, forecast_eps, forecast_method, ttm_eps, annual_eps_est,
      pe_q1, pe_q2, pe_q3, pe_q4, pe_q5,
      price_b1, price_b2, price_b3, price_b4, price_b5,
      current_close, tier, eps_grade, pe_percentile, months_covered, status, updated_at
    ) VALUES(
      :stock_id, :as_of, :forecast_eps, :forecast_method, :ttm_eps, :annual_eps_est,
      :pe_q1, :pe_q2, :pe_q3, :pe_q4, :pe_q5,
      :price_b1, :price_b2, :price_b3, :price_b4, :price_b5,
      :current_close, :tier, :eps_grade, :pe_percentile, :months_covered, :status, :updated_at
    )
    ON CONFLICT(stock_id) DO UPDATE SET
      as_of=excluded.as_of,
      forecast_eps=excluded.forecast_eps,
      forecast_method=excluded.forecast_method,
      ttm_eps=excluded.ttm_eps,
      annual_eps_est=excluded.annual_eps_est,
      pe_q1=excluded.pe_q1, pe_q2=excluded.pe_q2, pe_q3=excluded.pe_q3,
      pe_q4=excluded.pe_q4, pe_q5=excluded.pe_q5,
      price_b1=excluded.price_b1, price_b2=excluded.price_b2, price_b3=excluded.price_b3,
      price_b4=excluded.price_b4, price_b5=excluded.price_b5,
      current_close=excluded.current_close,
      tier=excluded.tier, eps_grade=excluded.eps_grade,
      pe_percentile=excluded.pe_percentile,
      months_covered=excluded.months_covered,
      status=excluded.status,
      updated_at=excluded.updated_at
    """
    written = upsert_many(db, sql, snap_rows)
    return {"stocks": stocks_done, "rows_upserted": written, "as_of": str(as_of)}


def get_valuation(db: Session, stock_id: str, as_of: date | None = None) -> dict[str, Any]:
    as_of = as_of or date.today()
    _ensure_theme_cache_table(db)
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
        snap = {k: row._mapping[k] for k in cols}
        eps = snap.get("annual_eps_est") or snap.get("forecast_eps")
        close = snap.get("current_close")
        try:
            snap["current_pe"] = float(close) / float(eps) if close is not None and eps and float(eps) > 0 else None
        except Exception:
            snap["current_pe"] = None
        snap["tier_rank"] = TIER_RANK.get(str(snap.get("tier") or ""), None)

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
        import json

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
            {"ym": r[0], "pe": r[1], "close_avg": r[2], "ttm_eps": r[3]} for r in pe_hist
        ],
        "revenue_history": [
            {"date": r[0], "revenue": r[1], "yoy_pct": r[2]} for r in rev_hist
        ],
        "tiers": TIERS,
        "price_bounds": {
            "b1": snap.get("price_b1"),
            "b2": snap.get("price_b2"),
            "b3": snap.get("price_b3"),
            "b4": snap.get("price_b4"),
            "b5": snap.get("price_b5"),
        },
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
        WHEN v.current_close IS NOT NULL AND v.annual_eps_est IS NOT NULL AND v.annual_eps_est > 0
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

        m = dict(r._mapping)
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
