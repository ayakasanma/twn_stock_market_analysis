from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Callable

from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.config import get_settings
from backend.services.branch_classifier import next_day_pressure_stocks, swing_main_stocks
from backend.services.etf_holdings_loader import (
    etf_data_status,
    import_github_active_etf_history,
    load_etf_holdings,
    load_etf_list,
)
from backend.services.pattern_ranker import get_pattern_rankings
from backend.services.public_data_loader import (
    load_custodian_tdcc,
    load_twse_public_data,
    select_active_stock_ids,
)
from backend.services.screen_cache import cached_screen, invalidate_as_of
from backend.services.screening_engine import (
    screening_high_risk,
    screening_rising_storm,
    screening_seven_factors,
)
from backend.services.sinotrade_chip_loader import load_sinotrade_daily_chip
from backend.services.sinotrade_market_loader import bootstrap_free_data, load_sinotrade_kline, load_stock_list_free
from backend.services.sinotrade_market_loader import load_real_eps_sinotrade
from backend.services.sql_compat import FOUR_DIGIT_STOCK_SQL
from backend.services.stock_theme import rebuild_stock_theme_cache, secondary_refine_theme_cache
from backend.services.valuation_engine import build_monthly_pe, rebuild_valuation_snapshot


Progress = Callable[[str, int], None]


def _report(progress_cb: Progress | None, message: str, progress: int) -> None:
    if progress_cb:
        progress_cb(message, max(0, min(100, int(progress))))


def _table_count(db: Session, table_name: str) -> int:
    try:
        return int(db.execute(text(f"SELECT COUNT(*) FROM {table_name}")).scalar() or 0)
    except Exception:
        return 0


def _to_date(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, date):
        return value
    try:
        return datetime.fromisoformat(str(value)[:10]).date()
    except Exception:
        return None


def latest_kline_date(db: Session) -> date | None:
    row = db.execute(text("SELECT MAX(date) FROM kline_technical")).fetchone()
    return _to_date(row[0] if row else None)


def ensure_base_dataset(
    db: Session,
    progress_cb: Progress | None = None,
    *,
    allow_bootstrap: bool = True,
    force_bootstrap: bool = False,
) -> dict[str, Any]:
    settings = get_settings()
    stock_count = _table_count(db, "stock_basic")
    kline_count = _table_count(db, "kline_technical")
    result: dict[str, Any] = {
        "stock_count_before": stock_count,
        "kline_count_before": kline_count,
        "bootstrap": None,
        "stock_list": None,
    }

    if stock_count == 0 and allow_bootstrap:
        _report(progress_cb, "載入股票清單", 5)
        result["stock_list"] = load_stock_list_free(db)
        stock_count = _table_count(db, "stock_basic")

    if kline_count == 0 and allow_bootstrap:
        _report(progress_cb, "首次建立免費資料集", 10)
        result["bootstrap"] = bootstrap_free_data(
            db,
            limit=settings.data_refresh_bootstrap_limit,
            bars=settings.data_refresh_bootstrap_bars,
            max_workers=settings.data_refresh_max_workers,
            progress_cb=lambda stage, pct: _report(progress_cb, f"首次資料集：{stage}", 10 + int(pct * 0.55)),
        )
    elif force_bootstrap and allow_bootstrap:
        bars = max(60, int(settings.data_refresh_bootstrap_bars or 240))
        rows = db.execute(
            text(
                f"""
                SELECT s.stock_id, COALESCE(k.rows_n, 0) AS rows_n
                FROM stock_basic s
                LEFT JOIN (
                  SELECT stock_id, COUNT(*) AS rows_n
                  FROM kline_technical
                  GROUP BY stock_id
                ) k ON k.stock_id = s.stock_id
                WHERE {FOUR_DIGIT_STOCK_SQL.replace("stock_id", "s.stock_id")}
                  AND COALESCE(k.rows_n, 0) < :bars
                ORDER BY s.stock_id
                """
            ),
            {"bars": bars},
        ).fetchall()
        ids = [str(r[0]) for r in rows if r and r[0]]
        if settings.data_refresh_bootstrap_limit > 0:
            ids = ids[: settings.data_refresh_bootstrap_limit]
        if ids:
            _report(progress_cb, f"補齊 {len(ids)} 檔 K 線至 {bars} 根", 12)
            result["bootstrap"] = {
                "mode": "kline_gap_fill",
                "bars": bars,
                "stocks_missing_or_partial": len(ids),
                "kline": load_sinotrade_kline(
                    db,
                    ids,
                    bars=bars,
                    max_workers=settings.data_refresh_max_workers,
                    progress_cb=lambda i, n: _report(
                        progress_cb,
                        f"補齊 K 線 {i}/{n}",
                        12 + int(i / max(n, 1) * 48),
                    ),
                ),
            }
        else:
            result["bootstrap"] = {
                "mode": "kline_gap_fill",
                "bars": bars,
                "status": "already_ready",
                "stocks_missing_or_partial": 0,
            }

    result["stock_count_after"] = _table_count(db, "stock_basic")
    result["kline_count_after"] = _table_count(db, "kline_technical")
    return result


def catch_up_market_data(db: Session, progress_cb: Progress | None = None) -> dict[str, Any]:
    settings = get_settings()
    latest = latest_kline_date(db)
    if latest is None:
        return {"status": "empty_db"}

    today = date.today()
    if latest >= today:
        start = max(latest - timedelta(days=35), today - timedelta(days=35))
        _report(progress_cb, "回補近月法人資料", 68)
        result = load_twse_public_data(db, start, latest, max_workers=settings.data_refresh_max_workers)
        result["status"] = "institutional_refresh"
        return result

    start = latest + timedelta(days=1)
    _report(progress_cb, f"補齊行情 {start} 至 {today}", 65)
    result = load_twse_public_data(db, start, today, max_workers=settings.data_refresh_max_workers)
    result["status"] = "market_catch_up"
    result["latest_before"] = str(latest)
    result["target"] = str(today)
    return result


def refresh_mainforce(db: Session, progress_cb: Progress | None = None) -> dict[str, Any]:
    settings = get_settings()
    _report(progress_cb, "更新主力分點資料", 75)
    ids = select_active_stock_ids(db, min_volume=1000, limit=settings.data_refresh_mainforce_limit)
    if not ids:
        return {"status": "skipped", "reason": "no_active_stock_ids"}
    return load_sinotrade_daily_chip(db, ids)


def refresh_etf_holdings(db: Session, progress_cb: Progress | None = None) -> dict[str, Any]:
    _report(progress_cb, "更新 ETF 持股", 82)
    try:
        if _table_count(db, "etf_basic") == 0:
            load_etf_list(db)
        out: dict[str, Any] = {"status_before": etf_data_status(db)}
        if int(out["status_before"].get("snapshot_days") or 0) < 2:
            _report(progress_cb, "回補 ETF 歷史快照", 81)
            out["github_import"] = import_github_active_etf_history(db)
        _report(progress_cb, "更新 ETF 最新持股", 82)
        out["moneydj_load"] = load_etf_holdings(
            db,
            include_passive=False,
            passive_limit=0,
            max_workers=min(get_settings().data_refresh_max_workers, 4),
        )
        out["status_after"] = etf_data_status(db)
        return out
    except Exception as exc:
        return {"status": "failed", "error": str(exc)[:300]}


def refresh_custodian_data(db: Session, progress_cb: Progress | None = None) -> dict[str, Any]:
    _report(progress_cb, "更新集保戶數", 84)
    try:
        result = load_custodian_tdcc(db)
        result["status"] = "tdcc_latest"
        return result
    except Exception as exc:
        return {"status": "failed", "error": str(exc)[:300]}


def refresh_stock_themes(db: Session, progress_cb: Progress | None = None) -> dict[str, Any]:
    _report(progress_cb, "重建主題標籤", 84)
    try:
        rebuilt = rebuild_stock_theme_cache(db)
        refined = secondary_refine_theme_cache(db)
        return {"rebuilt": rebuilt, "refined": refined}
    except Exception as exc:
        return {"status": "failed", "error": str(exc)[:300]}


def ensure_valuation_inputs(db: Session, progress_cb: Progress | None = None) -> dict[str, Any]:
    settings = get_settings()
    rows = db.execute(
        text(
            f"""
            SELECT s.stock_id,
                   COALESCE(e.rows_n, 0) AS eps_rows,
                   e.latest_eps_date
            FROM stock_basic s
            LEFT JOIN (
              SELECT stock_id, COUNT(*) AS rows_n, MAX(date) AS latest_eps_date
              FROM quarterly_eps
              GROUP BY stock_id
            ) e ON e.stock_id = s.stock_id
            WHERE {FOUR_DIGIT_STOCK_SQL.replace("stock_id", "s.stock_id")}
            ORDER BY s.stock_id
            """
        )
    ).fetchall()
    missing_eps = [str(r[0]) for r in rows if int(r[1] or 0) < 4]
    result: dict[str, Any] = {
        "stocks_checked": len(rows),
        "eps_missing_or_partial": len(missing_eps),
        "eps": None,
        "monthly_pe": None,
    }

    if missing_eps:
        _report(progress_cb, f"補齊 EPS {len(missing_eps)} 檔", 85)
        result["eps"] = load_real_eps_sinotrade(
            db,
            missing_eps,
            max_workers=min(settings.data_refresh_max_workers, 6),
            progress_cb=lambda i, n: _report(
                progress_cb,
                f"補齊 EPS {i}/{n}",
                85 + int(i / max(n, 1) * 6),
            ),
        )
    else:
        result["eps"] = {"status": "already_ready"}

    _report(progress_cb, "重建月均 PE", 91)
    result["monthly_pe"] = build_monthly_pe(db, years=5)
    return result


def warm_screen_cache(db: Session, progress_cb: Progress | None = None) -> dict[str, Any]:
    as_of = latest_kline_date(db)
    if as_of is None:
        return {"status": "skipped", "reason": "no_kline_data"}

    _report(progress_cb, "預熱篩選快取", 88)
    invalidate_as_of(db, as_of=as_of)
    warmed: dict[str, Any] = {"as_of": str(as_of)}

    rising = cached_screen(
        db,
        "rising",
        as_of,
        {"min_volume": 1000, "use_branch": False},
        lambda: screening_rising_storm(db, as_of, min_volume=1000),
    )
    warmed["rising"] = len(rising)

    high_risk = cached_screen(
        db,
        "high_risk",
        as_of,
        {"lookback": 5, "rise_threshold": 20.0, "min_volume": 1000, "use_branch": False},
        lambda: screening_high_risk(db, as_of, min_volume=1000),
    )
    warmed["high_risk"] = len(high_risk)

    seven = cached_screen(
        db,
        "seven_factors",
        as_of,
        {"min_volume": 1000, "consecutive_days": 3, "use_branch": False, "min_bull": 0},
        lambda: screening_seven_factors(db, as_of, min_volume=1000),
    )
    warmed["seven_factors"] = len(seven)

    try:
        warmed["next_day_pressure"] = len(next_day_pressure_stocks(db, as_of, min_net_buy=300))
    except Exception as exc:
        warmed["next_day_pressure_error"] = str(exc)[:200]

    try:
        warmed["swing_main"] = len(swing_main_stocks(db, as_of, lookback=20, min_net=1500))
    except Exception as exc:
        warmed["swing_main_error"] = str(exc)[:200]

    try:
        warmed["pattern_rankings"] = get_pattern_rankings(db, force=False, top_n=20, min_volume=1000)
    except Exception as exc:
        warmed["pattern_rankings_error"] = str(exc)[:200]

    return warmed


def run_refresh_pipeline(
    db: Session,
    *,
    mode: str = "daily",
    progress_cb: Progress | None = None,
) -> dict[str, Any]:
    mode = (mode or "daily").strip().lower()
    started_at = datetime.now().isoformat(timespec="seconds")
    result: dict[str, Any] = {"mode": mode, "started_at": started_at}

    _report(progress_cb, "檢查資料庫", 2)
    result["base_dataset"] = ensure_base_dataset(
        db,
        progress_cb=progress_cb,
        allow_bootstrap=mode != "warm",
        force_bootstrap=mode == "bootstrap",
    )

    if mode in {"daily", "full", "bootstrap"}:
        result["market"] = catch_up_market_data(db, progress_cb=progress_cb)

    if mode in {"daily", "full"}:
        result["mainforce"] = refresh_mainforce(db, progress_cb=progress_cb)
        result["etf"] = refresh_etf_holdings(db, progress_cb=progress_cb)

    if mode in {"daily", "full", "bootstrap"}:
        result["custodian"] = refresh_custodian_data(db, progress_cb=progress_cb)

    if mode in {"daily", "full", "bootstrap", "warm"}:
        result["themes"] = refresh_stock_themes(db, progress_cb=progress_cb)
        if mode in {"daily", "full", "bootstrap"}:
            result["valuation_inputs"] = ensure_valuation_inputs(db, progress_cb=progress_cb)
        _report(progress_cb, "重建估值快照", 96)
        try:
            result["valuation"] = rebuild_valuation_snapshot(db)
        except Exception as exc:
            result["valuation"] = {"status": "failed", "error": str(exc)[:300]}
        result["cache"] = warm_screen_cache(db, progress_cb=progress_cb)

    _report(progress_cb, "完成", 100)
    result["finished_at"] = datetime.now().isoformat(timespec="seconds")
    return result
