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
    select_tracked_etf_ids,
)
from backend.services.etf_toolkit import load_etf_dividend_calendar, refresh_etf_price_history
from backend.services.derivatives_loader import refresh_derivatives
from backend.services.data_quality import audit_and_repair_kline_data
from backend.services.warrant_flow import refresh_warrant_flows
from backend.services.supply_chain_intelligence import refresh_global_indicators
from backend.services.industry_taxonomy import audit_industry_taxonomy, build_stock_segment_map
from backend.services.price_transmission import refresh_segment_metrics
from backend.services.pattern_ranker import get_pattern_rankings
from backend.services.public_data_loader import (
    load_custodian_tdcc,
    load_custodian_tdcc_history,
    load_twse_public_data,
    select_active_stock_ids,
)
from backend.services.screen_cache import cached_screen, invalidate_as_of
from backend.services.screening_engine import (
    screening_high_risk,
    screening_rising_storm,
    screening_seven_factors,
)
from backend.services.financial_loader import load_latest_monthly_revenue
from backend.services.sinotrade_chip_loader import (
    load_sinotrade_daily_chip,
    load_sinotrade_daily_chip_history,
    minimum_snapshot_rows_for_volume,
    purge_low_density_daily_chip_snapshots,
)
from backend.services.sinotrade_market_loader import (
    PRODUCTION_MIN_STOCK_COUNT,
    bootstrap_free_data,
    load_sinotrade_kline,
    load_stock_list_free,
)
from backend.services.sinotrade_market_loader import load_real_eps_sinotrade
from backend.services.scheduled_refresh import production_freshness_report
from backend.services.sql_compat import FOUR_DIGIT_STOCK_SQL
from backend.services.stock_theme import rebuild_stock_theme_cache, secondary_refine_theme_cache
from backend.services.company_profile import rebuild_company_profile_cache
from backend.services.stock_profile_loader import enrich_stock_profiles_from_twse_openapi
from backend.services.stock_profile_web_loader import enrich_stock_profiles_from_websites
from backend.services.valuation_engine import build_monthly_pe, rebuild_valuation_snapshot
from backend.services.valuation_inputs import (
    discover_forward_eps_candidates,
    sync_capital_snapshots,
    sync_curated_valuation_inputs,
)


Progress = Callable[[str, int], None]


def _report(progress_cb: Progress | None, message: str, progress: int) -> None:
    if progress_cb:
        progress_cb(message, max(0, min(100, int(progress))))


def _latest_mainforce_worker_count(configured: object) -> int:
    """Cap latest-page concurrency without forcing a higher configured value."""
    try:
        workers = int(configured or 1)
    except (TypeError, ValueError):
        workers = 1
    return max(1, min(6, workers))


def _table_count(db: Session, table_name: str) -> int:
    try:
        return int(db.execute(text(f"SELECT COUNT(*) FROM {table_name}")).scalar() or 0)
    except Exception:
        return 0


def _require_complete_stock_list(result: dict[str, Any]) -> None:
    """Fail closed before later stages can use a partial stock universe."""
    if not isinstance(result, dict) or result.get("error"):
        raise RuntimeError(
            str((result or {}).get("error") or "official stock list refresh failed")
        )
    total = int(result.get("twse_tpex_total") or 0)
    if total < PRODUCTION_MIN_STOCK_COUNT:
        raise RuntimeError(
            f"official stock list returned {total} < {PRODUCTION_MIN_STOCK_COUNT}"
        )


def _to_date(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return datetime.fromisoformat(str(value)[:10]).date()
    except Exception:
        return None


def latest_kline_date(db: Session) -> date | None:
    row = db.execute(
        text(
            """
            SELECT MAX(date)
            FROM kline_technical
            WHERE open IS NOT NULL AND high IS NOT NULL
              AND low IS NOT NULL AND close IS NOT NULL
              AND volume IS NOT NULL
              AND open > 0 AND high > 0 AND low > 0 AND close > 0
              AND volume > 0
            """
        )
    ).fetchone()
    return _to_date(row[0] if row else None)


def _revalidate_mainforce_reuse(
    db: Session,
    preflight: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Re-check a successful exporter preflight after market repair stages.

    The production exporter performs the first strict check before starting the
    daily pipeline.  Stock-master, market-overlap, and data-quality stages can
    still mutate the database before mainforce runs, so a reused latest snapshot
    is accepted only when the same target remains valid immediately beforehand.
    A failed or malformed check returns observable evidence and makes the caller
    use the existing all-market latest loader.
    """
    if not isinstance(preflight, dict):
        return None
    target = _to_date(preflight.get("target_date"))
    if not bool(preflight.get("ok")) or target is None:
        return {
            "ok": False,
            "target_date": str(preflight.get("target_date") or ""),
            "snapshot": {},
            "market": {},
            "mainforce": {},
            "errors": list(preflight.get("errors") or ["production preflight was not reusable"]),
        }

    try:
        report = production_freshness_report(db)
    except Exception as exc:
        return {
            "ok": False,
            "target_date": target.isoformat(),
            "snapshot": {},
            "market": {},
            "mainforce": {},
            "errors": [f"persisted mainforce reuse validation failed: {str(exc)[:300]}"],
        }
    observed_target = _to_date(report.get("target_date")) if isinstance(report, dict) else None
    if observed_target != target:
        return {
            **(report if isinstance(report, dict) else {}),
            "ok": False,
            "target_date": observed_target.isoformat() if observed_target else "",
            "errors": [
                f"production target changed during refresh: {target.isoformat()} -> "
                f"{observed_target.isoformat() if observed_target else 'unknown'}"
            ],
        }
    return report


def _latest_reported_quarter_cutoff(reference: date) -> date:
    """Latest quarter that should already be public on the given date."""
    candidates = [
        (date(reference.year - 1, 12, 31), date(reference.year, 3, 31)),
        (date(reference.year, 3, 31), date(reference.year, 5, 15)),
        (date(reference.year, 6, 30), date(reference.year, 8, 14)),
        (date(reference.year, 9, 30), date(reference.year, 11, 14)),
        (date(reference.year, 12, 31), date(reference.year + 1, 3, 31)),
    ]
    available = [quarter_end for quarter_end, published_on in candidates if published_on <= reference]
    return max(available) if available else date(reference.year - 1, 9, 30)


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
        _require_complete_stock_list(result["stock_list"])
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


def _today_market_already_audited(db: Session, latest: date, today: date) -> bool:
    if latest < today:
        return False
    try:
        kline_n = int(
            db.execute(
                text(
                    f"""
                    SELECT COUNT(DISTINCT k.stock_id)
                    FROM kline_technical k
                    JOIN stock_basic s ON s.stock_id = k.stock_id
                    WHERE {FOUR_DIGIT_STOCK_SQL.replace("stock_id", "s.stock_id")}
                      AND k.date = :d
                      AND k.open IS NOT NULL AND k.high IS NOT NULL
                      AND k.low IS NOT NULL AND k.close IS NOT NULL
                      AND k.open > 0 AND k.high > 0 AND k.low > 0 AND k.close > 0
                      AND k.volume IS NOT NULL AND k.volume > 0
                    """
                ),
                {"d": latest.isoformat()},
            ).scalar()
            or 0
        )
        if kline_n < PRODUCTION_MIN_STOCK_COUNT:
            return False
        audit_row = db.execute(text("SELECT MAX(run_at) FROM data_quality_audit")).fetchone()
        latest_audit = str(audit_row[0] or "")[:10] if audit_row and audit_row[0] else ""
        return latest_audit >= today.isoformat()
    except Exception:
        db.rollback()
        return False


def catch_up_market_data(
    db: Session,
    progress_cb: Progress | None = None,
    *,
    prefer_short_overlap: bool = False,
) -> dict[str, Any]:
    from backend.services.scheduled_refresh import taipei_today

    settings = get_settings()
    latest = latest_kline_date(db)
    if latest is None:
        return {"status": "empty_db"}

    today = taipei_today()
    target = max(latest, today)
    gap_days = max(0, (today - latest).days)
    if gap_days <= 35:
        if prefer_short_overlap and _today_market_already_audited(db, latest, today):
            overlap = 5
            status = "market_short_overlap_refresh"
        else:
            # Re-fetch a recent overlap so stale rows imported in shares are overwritten in lots.
            overlap = 35
            status = "market_overlap_refresh"
        start = latest - timedelta(days=overlap)
    else:
        overlap = 0
        start = latest + timedelta(days=1)
        status = "market_catch_up"
    _report(progress_cb, f"補齊並校正行情 {start} 至 {target}", 65)
    result = load_twse_public_data(db, start, target, max_workers=settings.data_refresh_max_workers)
    result["status"] = status
    result["latest_before"] = str(latest)
    result["target"] = str(target)
    result["overlap_days"] = overlap
    return result


def mainforce_history_coverage(
    db: Session,
    stock_ids: list[str],
    *,
    start: date,
    target_days: int,
) -> dict[str, dict[str, int]]:
    """Compare branch coverage with sessions that can actually exist per stock."""
    ids = list(dict.fromkeys(str(sid) for sid in stock_ids if str(sid)))
    if not ids:
        return {}
    params: dict[str, Any] = {"start": str(start)}
    if len(ids) <= 500:
        placeholders = ",".join(f":sid{i}" for i in range(len(ids)))
        params.update({f"sid{i}": sid for i, sid in enumerate(ids)})
        stock_filter = f"stock_id IN ({placeholders}) AND"
    else:
        stock_filter = ""
    coverage_rows = db.execute(
        text(
            f"""
            SELECT stock_id, COUNT(DISTINCT date) AS days_n
            FROM daily_chip
            WHERE {stock_filter} date >= :start
            GROUP BY stock_id
            """
        ),
        params,
    ).fetchall()
    eligible_rows = db.execute(
        text(
            f"""
            SELECT stock_id, COUNT(DISTINCT date) AS days_n
            FROM kline_technical
            WHERE {stock_filter} date >= :start
              AND open IS NOT NULL AND high IS NOT NULL
              AND low IS NOT NULL AND close IS NOT NULL
              AND open>0 AND high>0 AND low>0 AND close>0
              AND volume IS NOT NULL AND volume>0
            GROUP BY stock_id
            """
        ),
        params,
    ).fetchall()
    covered = {str(row[0]): int(row[1] or 0) for row in coverage_rows}
    eligible = {str(row[0]): int(row[1] or 0) for row in eligible_rows}
    return {
        sid: {
            "covered_days": covered.get(sid, 0),
            "eligible_days": eligible.get(sid, 0),
            "target_days": min(max(1, int(target_days)), eligible.get(sid, 0)),
        }
        for sid in ids
    }


def refresh_mainforce(
    db: Session,
    progress_cb: Progress | None = None,
    *,
    aggressive_history: bool = False,
    verified_latest_snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    settings = get_settings()
    reuse_target = (
        _to_date(verified_latest_snapshot.get("target_date"))
        if isinstance(verified_latest_snapshot, dict)
        and bool(verified_latest_snapshot.get("ok"))
        else None
    )
    latest_result: dict[str, Any]
    if reuse_target is not None:
        ids = select_active_stock_ids(
            db,
            min_volume=settings.data_refresh_mainforce_min_volume,
            limit=settings.data_refresh_mainforce_limit,
            as_of=reuse_target,
        )
        if ids:
            snapshot = verified_latest_snapshot.get("snapshot") or {}
            _report(progress_cb, "沿用已驗證關鍵分點最新資料", 73)
            latest_result = {
                "latest": {
                    "status": "reused_verified_snapshot",
                    "reused_verified_snapshot": True,
                    "verified_target_date": reuse_target.isoformat(),
                    "stocks_considered": len(ids),
                    "stocks_requested": 0,
                    "persisted_stocks": int(snapshot.get("target_mainforce_stocks") or 0),
                    "persisted_rows": int(snapshot.get("target_mainforce_rows") or 0),
                    "source_date_counts": {
                        reuse_target.isoformat(): int(snapshot.get("target_mainforce_stocks") or 0)
                    },
                    "row_floor_policy": (
                        (verified_latest_snapshot.get("mainforce") or {})
                        .get("thresholds", {})
                        .get("row_floor_policy")
                    ),
                    "full_density_stocks": int(
                        snapshot.get("target_mainforce_full_density_stocks") or 0
                    ),
                    "sparse_valid_stocks": int(
                        snapshot.get("target_mainforce_sparse_valid_stocks") or 0
                    ),
                    "stocks_below_required_rows": int(
                        snapshot.get("target_mainforce_below_required_stocks") or 0
                    ),
                },
                "low_density_cleanup": {
                    "status": "skipped",
                    "reason": "persisted snapshot passed the production row-floor gate",
                },
                "universe_stocks": len(ids),
                "stock_ids": ids,
            }
        else:
            # A strict wide preflight cannot normally have an empty active
            # universe.  Fail back to the established repair path rather than
            # turning malformed reuse evidence into a silent skip.
            latest_result = refresh_mainforce_latest(db, progress_cb=progress_cb)
    else:
        latest_result = refresh_mainforce_latest(db, progress_cb=progress_cb)
    ids = list(latest_result.pop("stock_ids", []))
    if not ids:
        return latest_result

    latest = latest_result["latest"]
    low_density_cleanup = latest_result.get("low_density_cleanup")

    from backend.services.scheduled_refresh import taipei_today

    as_of = reuse_target or latest_kline_date(db) or taipei_today()
    min_days = max(5, int(settings.data_refresh_mainforce_min_history_days or 60))
    history_days = max(min_days, int(settings.data_refresh_mainforce_history_days or 60))
    history_start = as_of - timedelta(days=history_days * 2)
    # The latest loader is the sole authority for the current session because it
    # applies the volume-aware current-snapshot contract. Historical catch-up keeps
    # its thin-page tolerance, so it must never reinsert a rejected current page.
    history_end = as_of - timedelta(days=1)
    coverage = mainforce_history_coverage(
        db,
        ids,
        start=history_start,
        target_days=min_days,
    )
    incomplete = [
        sid
        for sid in ids
        if coverage[sid]["target_days"] > 0
        and coverage[sid]["covered_days"] < coverage[sid]["target_days"]
    ]
    base_limit = max(0, int(settings.data_refresh_mainforce_backfill_limit or 0))
    history_limit = min(len(incomplete), base_limit * (3 if aggressive_history else 1))
    backfill: dict[str, Any] | None = None
    if history_limit and history_end >= history_start:
        history_ids = incomplete[:history_limit]
        _report(progress_cb, f"累積關鍵分點歷史 {len(history_ids)} 檔", 77)
        backfill = load_sinotrade_daily_chip_history(
            db,
            history_ids,
            start_date=as_of - timedelta(days=history_days * 2),
            end_date=history_end,
            weekdays_only=True,
        )
    return {
        "latest": latest,
        "history": backfill,
        "low_density_cleanup": low_density_cleanup,
        "universe_stocks": len(ids),
        "history_target_days": min_days,
        "history_end_date": history_end.isoformat(),
        "history_recent_listing_adjustment": "min(target_days, valid_kline_sessions)",
        "history_incomplete_before": len(incomplete),
        "history_backfill_stocks": history_limit,
    }


def refresh_mainforce_latest(
    db: Session,
    progress_cb: Progress | None = None,
    *,
    as_of: date | None = None,
) -> dict[str, Any]:
    """Refresh the latest broker snapshot only, without the historical backfill."""
    from backend.services.scheduled_refresh import taipei_today

    settings = get_settings()
    _report(progress_cb, "更新關鍵分點最新資料", 73)
    ids = select_active_stock_ids(
        db,
        min_volume=settings.data_refresh_mainforce_min_volume,
        limit=settings.data_refresh_mainforce_limit,
        as_of=as_of,
    )
    if not ids:
        return {"status": "skipped", "reason": "no_active_stock_ids"}
    target_date = as_of or latest_kline_date(db) or taipei_today()
    id_set = set(ids)
    volume_rows = db.execute(
        text(
            """
            SELECT stock_id, volume
            FROM kline_technical
            WHERE date=:target_date AND volume IS NOT NULL AND volume>0
            """
        ),
        {"target_date": target_date.isoformat()},
    ).fetchall()
    minimum_rows_by_stock = {
        str(row[0]): minimum_snapshot_rows_for_volume(row[1])
        for row in volume_rows
        if str(row[0]) in id_set
    }
    low_density_cleanup = purge_low_density_daily_chip_snapshots(
        db,
        target_date,
        minimum_rows_by_stock=minimum_rows_by_stock,
    )
    latest = load_sinotrade_daily_chip(
        db,
        ids,
        max_workers=_latest_mainforce_worker_count(settings.data_refresh_max_workers),
        include_details=False,
        minimum_rows_by_stock=minimum_rows_by_stock,
        expected_trade_date=target_date,
    )
    return {
        "latest": latest,
        "low_density_cleanup": low_density_cleanup,
        "universe_stocks": len(ids),
        # Kept private to the caller so refresh_mainforce() can reuse the exact
        # same selected universe without issuing a second market query.
        "stock_ids": ids,
    }


def refresh_etf_holdings(db: Session, progress_cb: Progress | None = None) -> dict[str, Any]:
    from backend.services.scheduled_refresh import taipei_today

    _report(progress_cb, "更新 ETF 持股", 82)
    try:
        out: dict[str, Any] = {"status_before": etf_data_status(db)}
        # The current TWSE master is the release universe.  Refresh it on every
        # mutating production run; load_etf_list() stages and validates the
        # complete response before atomically pruning retired rows.
        out["list"] = load_etf_list(db)
        if int(out["status_before"].get("snapshot_days") or 0) < 2:
            _report(progress_cb, "回補 ETF 歷史快照", 81)
            out["github_import"] = import_github_active_etf_history(db)
        _report(progress_cb, "更新 ETF 最新持股", 82)
        out["moneydj_load"] = load_etf_holdings(
            db,
            include_passive=True,
            passive_limit=30,
            max_workers=min(get_settings().data_refresh_max_workers, 4),
        )
        tracked_ids = select_tracked_etf_ids(db, include_passive=True, passive_limit=30)
        price_target = latest_kline_date(db) or taipei_today()
        try:
            out["price_history"] = refresh_etf_price_history(
                db,
                etf_ids=tracked_ids,
                as_of=price_target,
                max_workers=min(get_settings().data_refresh_max_workers, 4),
            )
        except Exception as exc:
            db.rollback()
            out["price_history"] = {"status": "failed", "error": str(exc)[:300]}
        try:
            out["dividend_calendar"] = load_etf_dividend_calendar(
                db,
                etf_ids=tracked_ids,
                as_of=price_target,
            )
        except Exception as exc:
            db.rollback()
            out["dividend_calendar"] = {"status": "failed", "error": str(exc)[:300]}
        price_ok = bool((out.get("price_history") or {}).get("coverage_ok"))
        dividend_result = out.get("dividend_calendar") or {}
        dividend_ok = bool(
            tracked_ids
            and dividend_result.get("status") == "success"
            and int(dividend_result.get("covered_etfs") or 0) == len(tracked_ids)
        )
        out["tracked_etf_count"] = len(tracked_ids)
        out["errors"] = [
            *([] if price_ok else list((out.get("price_history") or {}).get("errors") or ["ETF price freshness gate failed"])),
            *(
                []
                if dividend_ok
                else [
                    "ETF dividend coverage gate failed: "
                    f"{int(dividend_result.get('covered_etfs') or 0)}/{len(tracked_ids)}"
                ]
            ),
        ]
        out["status"] = "success" if price_ok and dividend_ok else "failed"
        out["status_after"] = etf_data_status(db)
        return out
    except Exception as exc:
        db.rollback()
        error = str(exc)[:300]
        return {"status": "failed", "error": error, "errors": [error]}


def refresh_custodian_data(db: Session, progress_cb: Progress | None = None) -> dict[str, Any]:
    _report(progress_cb, "更新集保戶數", 84)
    try:
        result = load_custodian_tdcc(db)
        missing_rows = db.execute(
            text(
                """
                SELECT s.stock_id
                FROM stock_basic s
                LEFT JOIN (
                  SELECT stock_id, COUNT(DISTINCT date) AS date_n
                  FROM custodian_shareholders
                  GROUP BY stock_id
                ) c ON c.stock_id=s.stock_id
                LEFT JOIN kline_technical k
                  ON k.stock_id=s.stock_id
                 AND k.date=(SELECT MAX(date) FROM kline_technical WHERE stock_id=s.stock_id)
                WHERE LENGTH(s.stock_id)=4
                  AND s.stock_id GLOB '[0-9][0-9][0-9][0-9]'
                  AND COALESCE(c.date_n, 0) < 2
                ORDER BY COALESCE(k.volume, 0) DESC, s.stock_id
                LIMIT 240
                """
            )
        ).fetchall()
        missing_ids = [str(row[0]) for row in missing_rows if row and row[0]]
        if missing_ids:
            _report(progress_cb, "回補集保兩週比較基準", 85)
            result["history_backfill"] = load_custodian_tdcc_history(
                db,
                missing_ids,
                weeks=2,
                max_workers=6,
            )
        result["status"] = "tdcc_latest"
        return result
    except Exception as exc:
        db.rollback()
        return {"status": "failed", "error": str(exc)[:300]}


def refresh_stock_themes(
    db: Session,
    progress_cb: Progress | None = None,
    *,
    profile_refresh_mode: str = "none",
) -> dict[str, Any]:
    _report(progress_cb, "重建主題標籤", 84)
    try:
        refresh_profiles = profile_refresh_mode in {"incremental", "full"}
        official_profiles: dict[str, Any] | None = None
        if refresh_profiles:
            official_profiles = enrich_stock_profiles_from_twse_openapi(db)
        rebuilt = rebuild_stock_theme_cache(db)
        website_profiles: dict[str, Any] | None = None
        if refresh_profiles:
            website_profiles = enrich_stock_profiles_from_websites(
                db,
                only_other_group=False,
                only_missing=profile_refresh_mode == "incremental",
                max_workers=20,
                limit=400 if profile_refresh_mode == "incremental" else None,
            )
        refined = secondary_refine_theme_cache(db)
        taxonomy = build_stock_segment_map(db)
        company_profiles = rebuild_company_profile_cache(db)
        return {
            "official_profiles": official_profiles,
            "website_profiles": website_profiles,
            "rebuilt": rebuilt,
            "refined": refined,
            "taxonomy": taxonomy,
            "company_profiles": company_profiles,
            "taxonomy_audit": audit_industry_taxonomy(db),
        }
    except Exception as exc:
        db.rollback()
        return {"status": "failed", "error": str(exc)[:300]}


def ensure_valuation_inputs(db: Session, progress_cb: Progress | None = None) -> dict[str, Any]:
    from backend.services.scheduled_refresh import taipei_today

    settings = get_settings()
    curated_result = sync_curated_valuation_inputs(db)
    discovery_result = discover_forward_eps_candidates(db)
    _report(progress_cb, "同步MOPS公開股本", 85)
    capital_result = sync_capital_snapshots(db)
    _report(progress_cb, "同步最新月營收", 85)
    try:
        revenue_result: dict[str, Any] = load_latest_monthly_revenue(db)
    except Exception as exc:
        db.rollback()
        revenue_result = {"status": "failed", "error": str(exc)[:300]}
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
    expected_eps_date = _latest_reported_quarter_cutoff(taipei_today())
    missing_eps = [
        str(r[0])
        for r in rows
        if int(r[1] or 0) < 4 or (_to_date(r[2]) is None or _to_date(r[2]) < expected_eps_date)
    ]
    result: dict[str, Any] = {
        "stocks_checked": len(rows),
        "eps_missing_or_partial": len(missing_eps),
        "expected_eps_date": str(expected_eps_date),
        "revenue": revenue_result,
        "curated": curated_result,
        "discovery": discovery_result,
        "capital": capital_result,
        "eps": None,
        "monthly_pe": None,
    }

    if missing_eps:
        _report(progress_cb, f"補齊或更新 EPS {len(missing_eps)} 檔", 86)
        result["eps"] = load_real_eps_sinotrade(
            db,
            missing_eps,
            max_workers=min(settings.data_refresh_max_workers, 6),
            progress_cb=lambda i, n: _report(
                progress_cb,
                f"補齊 EPS {i}/{n}",
                86 + int(i / max(n, 1) * 5),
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
        {"min_volume": 1000, "use_branch": True},
        lambda: screening_rising_storm(db, as_of, min_volume=1000, use_branch_for_main=True),
    )
    warmed["rising"] = len(rising)

    high_risk = cached_screen(
        db,
        "high_risk",
        as_of,
        {"lookback": 5, "rise_threshold": 10.0, "min_volume": 1000, "use_branch": True},
        lambda: screening_high_risk(
            db,
            as_of,
            lookback_short=5,
            rise_threshold_pct=10.0,
            min_volume=1000,
            use_branch_for_main=True,
        ),
    )
    warmed["high_risk"] = len(high_risk)

    seven = cached_screen(
        db,
        "seven_factors",
        as_of,
        {"min_volume": 1000, "consecutive_days": 3, "use_branch": True, "min_bull": 0},
        lambda: screening_seven_factors(db, as_of, min_volume=1000, use_branch=True),
    )
    warmed["seven_factors"] = len(seven)

    try:
        warmed["next_day_pressure"] = len(next_day_pressure_stocks(db, as_of, min_net_buy=500))
    except Exception as exc:
        db.rollback()
        warmed["next_day_pressure_error"] = str(exc)[:200]

    try:
        warmed["swing_main"] = len(swing_main_stocks(db, as_of, lookback=20, min_net=2000))
    except Exception as exc:
        db.rollback()
        warmed["swing_main_error"] = str(exc)[:200]

    try:
        pr = get_pattern_rankings(db, force=False, top_n=20, min_volume=1000)
        warmed["pattern_rankings"] = {
            "as_of": pr.get("as_of") if isinstance(pr, dict) else None,
            "count": len((pr or {}).get("items") or []) if isinstance(pr, dict) else 0,
            "sections": len((pr or {}).get("sections") or []) if isinstance(pr, dict) else 0,
        }
    except Exception as exc:
        db.rollback()
        warmed["pattern_rankings_error"] = str(exc)[:200]

    return warmed


def run_refresh_pipeline(
    db: Session,
    *,
    mode: str = "daily",
    progress_cb: Progress | None = None,
    mainforce_reuse_preflight: dict[str, Any] | None = None,
) -> dict[str, Any]:
    mode = (mode or "daily").strip().lower()
    started_at = datetime.now().isoformat(timespec="seconds")
    result: dict[str, Any] = {"mode": mode, "started_at": started_at}

    _report(progress_cb, "檢查資料庫", 2)
    result["base_dataset"] = ensure_base_dataset(
        db,
        progress_cb=progress_cb,
        allow_bootstrap=mode != "warm",
        force_bootstrap=mode in {"bootstrap", "full"},
    )

    if mode in {"daily", "full", "bootstrap"}:
        _report(progress_cb, "更新上市上櫃股票主檔", 63)
        result["stock_list_refresh"] = load_stock_list_free(db)
        _require_complete_stock_list(result["stock_list_refresh"])

    if mode in {"daily", "full", "bootstrap"}:
        result["market"] = catch_up_market_data(
            db,
            progress_cb=progress_cb,
            prefer_short_overlap=(mode == "daily"),
        )

    if mode in {"daily", "full", "bootstrap"}:
        _report(progress_cb, "稽核 K 線成交量與價格欄位", 70)
        result["data_quality"] = audit_and_repair_kline_data(
            db,
            fix=True,
            lookback_days=2000 if mode in {"full", "bootstrap"} else 60,
        )

    if mode in {"daily", "full", "bootstrap"}:
        reuse_check = (
            _revalidate_mainforce_reuse(db, mainforce_reuse_preflight)
            if mode == "daily" and mainforce_reuse_preflight is not None
            else None
        )
        if mainforce_reuse_preflight is not None:
            result["mainforce_reuse_check"] = reuse_check
        result["mainforce"] = refresh_mainforce(
            db,
            progress_cb=progress_cb,
            aggressive_history=mode in {"full", "bootstrap"},
            verified_latest_snapshot=(
                reuse_check if isinstance(reuse_check, dict) and reuse_check.get("ok") else None
            ),
        )

    if mode in {"daily", "full", "bootstrap"}:
        result["etf"] = refresh_etf_holdings(db, progress_cb=progress_cb)

    if mode in {"daily", "full", "bootstrap"}:
        result["custodian"] = refresh_custodian_data(db, progress_cb=progress_cb)

    if mode in {"daily", "full", "bootstrap"}:
        _report(progress_cb, "更新可轉債與股票期貨", 86)
        result["derivatives"] = refresh_derivatives(db)
        _report(progress_cb, "彙總權證異常活動", 87)
        try:
            result["warrants"] = refresh_warrant_flows(db)
        except Exception as exc:
            db.rollback()
            result["warrants"] = {"status": "failed", "error": str(exc)[:300]}

    if mode in {"daily", "full", "bootstrap", "warm"}:
        result["themes"] = refresh_stock_themes(
            db,
            progress_cb=progress_cb,
            profile_refresh_mode=(
                "full"
                if mode in {"full", "bootstrap"}
                else "incremental"
                if mode == "daily"
                else "none"
            ),
        )
        if mode in {"daily", "full", "bootstrap"}:
            _report(progress_cb, "更新海外產業指標", 88)
            try:
                result["global_indicators"] = refresh_global_indicators(
                    db,
                    full_history=mode in {"full", "bootstrap"},
                )
            except Exception as exc:
                db.rollback()
                result["global_indicators"] = {"status": "failed", "error": str(exc)[:300]}
            _report(progress_cb, "重算族群價格傳導指標", 89)
            try:
                result["segment_transmission"] = refresh_segment_metrics(db)
            except Exception as exc:
                db.rollback()
                result["segment_transmission"] = {"status": "failed", "error": str(exc)[:300]}
        else:
            _report(progress_cb, "重算產業指標與資料庫訊號", 89)
            try:
                result["segment_transmission"] = refresh_segment_metrics(db, scan_news=False)
            except Exception as exc:
                db.rollback()
                result["segment_transmission"] = {"status": "failed", "error": str(exc)[:300]}
        if mode in {"daily", "full", "bootstrap"}:
            result["valuation_inputs"] = ensure_valuation_inputs(db, progress_cb=progress_cb)
        _report(progress_cb, "重建估值快照", 96)
        try:
            result["valuation"] = rebuild_valuation_snapshot(db)
        except Exception as exc:
            db.rollback()
            result["valuation"] = {"status": "failed", "error": str(exc)[:300]}
        result["cache"] = warm_screen_cache(db, progress_cb=progress_cb)

    _report(progress_cb, "完成", 100)
    result["finished_at"] = datetime.now().isoformat(timespec="seconds")
    return result
