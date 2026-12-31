#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import math
import re
import shutil
import sys
import threading
import time
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable

from sqlalchemy import bindparam, inspect, text

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.database import SessionLocal, init_database_schema
from backend.services.branch_classifier import (
    key_branch_stocks,
    load_branch_nature_cache,
    next_day_pressure_stocks,
    swing_main_stocks,
)
from backend.services.data_status import database_status, stock_data_coverage
from backend.services.etf_holdings_loader import (
    _scoped_etf_ids,
    build_stock_etf_exposure,
    daily_etf_changes,
    empty_etf_exposure_payload,
    etf_data_status,
    etf_holdings_diff,
    etf_overview,
    etf_recommendations,
    etf_top_holdings_ranking,
    stock_flow_ranking,
)
from backend.services.etf_toolkit import etf_toolkit_payload
from backend.services.kline_read import aggregate_kline_bars, get_kline_metadata, get_kline_series, get_stock_name
from backend.services.pattern_catalog import get_catalog
from backend.services.pattern_ranker import get_pattern_rank_history_dates, get_pattern_rankings
from backend.services.refresh_pipeline import latest_kline_date, run_refresh_pipeline
from backend.services.scheduled_refresh import production_freshness_report
from backend.services.screen_cache import cached_screen
from backend.services.screening_engine import (
    screening_high_risk,
    screening_rising_storm,
    screening_seven_factors,
    screening_triple_confirmation,
)
from backend.services.stock_theme import get_stock_theme, list_stock_themes
from backend.services.entry_signal import build_entry_signals, integrate_strategy_decision
from backend.services.strategy_lab import get_strategy_lab_snapshot
from backend.services.stock_analysis import build_signal_alignment, stock_analysis_payload
from backend.services.supply_chain_intelligence import prepare_supply_chain_export_cache
from backend.services.industry_taxonomy import listed_global_leader_symbols, stock_search_index, supply_chain_map_payload
from backend.services.sql_compat import FOUR_DIGIT_STOCK_SQL
from backend.services.valuation_engine import (
    list_valuations,
    prepare_valuation_export_cache,
    valuation_detail_index,
)
from backend.services.valuation_inputs import valuation_review_queue
from backend.services.watchlist_store import list_watchlist


EXPECTED_STRATEGY_FAMILIES = {
    "breakout",
    "boll_squeeze",
    "ma20_pullback",
    "floor_reversal",
    "distribution_warning",
    "persistent_momentum",
    "signed_volume_continuation",
    "trend_filtered_reversion",
    "annual_high_proximity",
}


def _is_bool_like(value: Any) -> bool:
    if isinstance(value, bool):
        return True
    t = type(value)
    return t.__module__ == "numpy" and t.__name__ in ("bool", "bool_")


def _strict_nonneg_int(value: Any) -> int | None:
    if value is None or _is_bool_like(value):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        return int(value) if math.isfinite(value) and value >= 0 and value.is_integer() else None
    try:
        iv = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return iv if iv >= 0 else None


def require_current_mainforce_run(
    refresh_result: dict[str, Any] | None,
    *,
    refresh_mode: str,
    skip_refresh: bool,
    final_freshness: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Require a current HTTP attempt or strictly validated persisted reuse."""
    if skip_refresh or refresh_mode not in {"daily", "bootstrap", "full"}:
        return None
    mainforce = refresh_result.get("mainforce") if isinstance(refresh_result, dict) else None
    current_run = mainforce.get("latest") if isinstance(mainforce, dict) else None
    stocks_requested = (
        _strict_nonneg_int(current_run.get("stocks_requested"))
        if isinstance(current_run, dict)
        else None
    )
    if isinstance(current_run, dict) and stocks_requested is not None and stocks_requested > 0:
        return current_run

    if (
        refresh_mode == "daily"
        and isinstance(current_run, dict)
        and current_run.get("reused_verified_snapshot") is True
    ):
        initial = (
            refresh_result.get("production_preflight")
            if isinstance(refresh_result, dict)
            else None
        )
        recheck = (
            refresh_result.get("mainforce_reuse_check")
            if isinstance(refresh_result, dict)
            else None
        )
        target_values = (
            (initial or {}).get("target_date") if isinstance(initial, dict) else None,
            (recheck or {}).get("target_date") if isinstance(recheck, dict) else None,
            current_run.get("verified_target_date"),
            (final_freshness or {}).get("target_date")
            if isinstance(final_freshness, dict)
            else None,
        )

        def strict_evidence_ok(value: Any) -> bool:
            return (
                isinstance(value, dict)
                and value.get("ok") is True
                and isinstance(value.get("market"), dict)
                and value["market"].get("ok") is True
                and isinstance(value.get("mainforce"), dict)
                and value["mainforce"].get("ok") is True
            )

        if (
            strict_evidence_ok(initial)
            and strict_evidence_ok(recheck)
            and strict_evidence_ok(final_freshness)
            and all(target_values)
            and len({str(value) for value in target_values}) == 1
        ):
            return current_run
        raise RuntimeError(
            "production freshness gate rejected persisted mainforce reuse because "
            "initial, immediate, and final strict evidence did not agree"
        )

    raise RuntimeError(
        "production freshness gate requires a current mainforce refresh result "
        f"or strictly validated persisted reuse for refresh_mode={refresh_mode}"
    )


def require_current_etf_toolkit_run(
    refresh_result: dict[str, Any] | None,
    *,
    refresh_mode: str,
    skip_refresh: bool,
) -> dict[str, Any] | None:
    """Fail a production release when the ETF refresh kept stale/partial data."""
    if skip_refresh or refresh_mode not in {"daily", "bootstrap", "full"}:
        return None
    etf = refresh_result.get("etf") if isinstance(refresh_result, dict) else None
    price = etf.get("price_history") if isinstance(etf, dict) else None
    dividend = etf.get("dividend_calendar") if isinstance(etf, dict) else None
    tracked = _strict_nonneg_int(etf.get("tracked_etf_count")) if isinstance(etf, dict) else None
    covered = _strict_nonneg_int(dividend.get("covered_etfs")) if isinstance(dividend, dict) else None
    if (
        isinstance(etf, dict)
        and etf.get("status") == "success"
        and isinstance(price, dict)
        and price.get("coverage_ok") is True
        and isinstance(dividend, dict)
        and dividend.get("status") == "success"
        and tracked is not None
        and tracked > 0
        and covered is not None
        and covered == tracked
    ):
        return etf
    raw_errors = etf.get("errors") if isinstance(etf, dict) else None
    errors = list(raw_errors) if isinstance(raw_errors, list) else []
    detail = "; ".join(str(value) for value in errors) or "missing current ETF refresh evidence"
    raise RuntimeError("production ETF freshness/coverage gate failed: " + detail)


def _parse_iso_date(raw: Any) -> date | None:
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    if not raw:
        return None
    try:
        return date.fromisoformat(str(raw)[:10])
    except ValueError:
        return None


def write_export_checkpoint_report(
    db,
    output_path: Path,
    *,
    refresh_mode: str,
    status: str,
    preflight: dict[str, Any] | None,
    freshness: dict[str, Any] | None,
    refresh_result: dict[str, Any] | None,
    error: str | None = None,
) -> dict[str, Any]:
    """Write validated SQLite checkpoint evidence for deploy workflow cache preservation."""
    try:
        quick_check = str(db.execute(text("PRAGMA quick_check")).scalar() or "").strip().lower()
        quick_check_ok = quick_check == "ok"
    except Exception:
        db.rollback()
        quick_check_ok = False

    after_snap = (freshness or {}).get("snapshot") if isinstance(freshness, dict) else {}
    before_snap = (preflight or {}).get("snapshot") if isinstance(preflight, dict) else {}
    after_snap = after_snap if isinstance(after_snap, dict) else {}
    before_snap = before_snap if isinstance(before_snap, dict) else {}

    market_ok = bool(((freshness or {}).get("market") or {}).get("ok"))
    mainforce_ok = bool(((freshness or {}).get("mainforce") or {}).get("ok"))
    before_market_ok = bool(((preflight or {}).get("market") or {}).get("ok"))
    before_mainforce_ok = bool(((preflight or {}).get("mainforce") or {}).get("ok"))
    no_low_density = int(after_snap.get("target_mainforce_below_required_stocks") or 0) == 0

    progressed = bool(
        market_ok
        and (
            not before_market_ok
            or (mainforce_ok and not before_mainforce_ok)
            or int(after_snap.get("target_kline_stocks") or 0)
            > int(before_snap.get("target_kline_stocks") or 0)
            or int(after_snap.get("target_institutional_stocks") or 0)
            > int(before_snap.get("target_institutional_stocks") or 0)
            or int(after_snap.get("target_mainforce_stocks") or 0)
            > int(before_snap.get("target_mainforce_stocks") or 0)
        )
    )

    ready = False
    reason = "not_validated"
    if not quick_check_ok:
        ready = False
        reason = "sqlite_quick_check_failed"
    elif not no_low_density:
        ready = False
        reason = "low_density_mainforce_rows_present"
    elif status == "success":
        ready = True
        reason = "export_succeeded"
    elif market_ok and progressed:
        ready = True
        reason = (
            "validated_market_and_mainforce_checkpoint"
            if mainforce_ok
            else "validated_market_checkpoint"
        )
    elif market_ok:
        ready = False
        reason = "validated_market_unchanged"
    else:
        ready = False
        reason = "market_freshness_not_validated"

    wal_checkpointed = False
    if ready:
        try:
            db.execute(text("PRAGMA wal_checkpoint(TRUNCATE)"))
            wal_checkpointed = True
        except Exception:
            db.rollback()

    payload: dict[str, Any] = {
        "status": status,
        "refresh_mode": refresh_mode,
        "target_date": (freshness or {}).get("target_date") if isinstance(freshness, dict) else None,
        "aborted_stage": (refresh_result or {}).get("aborted_stage") if isinstance(refresh_result, dict) else None,
        "database_checkpoint_ready": ready,
        "database_checkpoint_reason": reason,
        "wal_checkpointed": wal_checkpointed,
        "validated_checkpoints": {
            "sqlite_quick_check_ok": quick_check_ok,
            "market_with_institutional_valid": market_ok,
            "mainforce_valid": mainforce_ok,
            "no_low_density_mainforce": no_low_density,
            "progressed_from_preflight": progressed,
        },
        "error": error[:1000] if error else None,
        "freshness": freshness,
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    return payload


def _run_refresh_with_production_preflight(
    db,
    *,
    refresh_mode: str,
    skip_refresh: bool,
    require_production_freshness: bool,
    progress_cb,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Run refresh while allowing only a strict daily cache reuse decision."""
    if skip_refresh or refresh_mode == "none":
        return None, None

    preflight: dict[str, Any] | None = None
    if refresh_mode == "daily" and require_production_freshness:
        try:
            preflight = production_freshness_report(db)
        except Exception as exc:
            # A preflight failure is a reason to use the established repair
            # path, not a reason to skip the refresh or lower a validator.
            preflight = {
                "ok": False,
                "target_date": None,
                "errors": [f"production preflight failed: {str(exc)[:300]}"],
            }
        print(
            "[static-export] persisted preflight "
            + json.dumps(preflight, ensure_ascii=False, default=str),
            flush=True,
        )

    expected_target = _parse_iso_date(preflight.get("target_date")) if isinstance(preflight, dict) else None
    fail_fast = bool(require_production_freshness and refresh_mode in {"daily", "bootstrap", "full"})
    refresh_result = run_refresh_pipeline(
        db,
        mode=refresh_mode,
        progress_cb=progress_cb,
        mainforce_reuse_preflight=preflight,
        fail_fast_on_production_freshness=fail_fast,
        expected_target=expected_target,
    )
    if preflight is not None:
        refresh_result["production_preflight"] = preflight
    return refresh_result, preflight


def api_slug(url: str) -> str:
    return (
        str(url)
        .lstrip("/")
        .replace("://", "_")
        .replace("/", "_")
        .replace("?", "_")
        .replace("&", "_")
        .replace("=", "_")
        .replace("%", "_")
        .replace(",", "_")
        .replace(":", "_")
    ).strip("_") or "root"


_SLUG_ORIGIN_RE = re.compile(r"^https?://[^/]+", re.IGNORECASE)
_SLUG_INVALID_RE = re.compile(r"[^0-9A-Za-z._-]+")
_SLUG_MULTI_UNDERSCORE_RE = re.compile(r"_+")


def api_slug_strict(url: Any) -> str:
    # Keep this in sync with frontend/src/stores/apiCache.js staticApiSlug().
    raw = "" if url is None else str(url)
    raw = _SLUG_ORIGIN_RE.sub("", raw).lstrip("/")
    slug = _SLUG_INVALID_RE.sub("_", raw)
    slug = _SLUG_MULTI_UNDERSCORE_RE.sub("_", slug).strip("_")
    return slug or "root"


def sanitize(value: Any) -> Any:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): sanitize(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [sanitize(v) for v in value]
    if hasattr(value, "item"):
        try:
            return sanitize(value.item())
        except Exception:
            pass
    return str(value)


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        rendered = json.dumps(
            payload,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
            allow_nan=False,
        )
    except (TypeError, ValueError):
        rendered = json.dumps(
            sanitize(payload),
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
            allow_nan=False,
        )
    path.write_text(rendered, encoding="utf-8")


class StaticApiExporter:
    def __init__(self, out_dir: Path):
        self.out_dir = out_dir
        self.urls: list[dict[str, Any]] = []

    def record(self, url: str, payload: Any, *, source: str = "computed") -> Any:
        file_name = f"{api_slug_strict(url)}.json"
        write_json(self.out_dir / file_name, payload)
        entry = {"url": url, "file": file_name, "source": source}
        if "/kline?" in url and isinstance(payload, dict):
            count_val = _strict_nonneg_int(payload.get("count"))
            bars_val = payload.get("bars")
            if count_val is None or count_val <= 0 or not isinstance(bars_val, list) or not bars_val:
                entry["empty"] = True
        self.urls.append(entry)
        return payload

    def fallback(self, url: str, payload: Any, error: Any) -> Any:
        message = str(error)[:500]
        fallback_payload = sanitize(payload)
        if isinstance(fallback_payload, dict):
            fallback_payload["_static_export_error"] = message
        result = self.record(url, fallback_payload, source="fallback")
        self.urls[-1]["error"] = message
        return result

    def safe(
        self,
        url: str,
        producer: Callable[[], Any],
        *,
        fallback: Any,
        source: str = "computed",
    ) -> Any:
        try:
            return self.record(url, producer(), source=source)
        except Exception as exc:
            return self.fallback(url, fallback, exc)

    def finish(self, extra: dict[str, Any]) -> None:
        manifest = {
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
            "count": len(self.urls),
            "urls": self.urls,
            **extra,
        }
        write_json(self.out_dir / "_manifest.json", manifest)


def export_etf_static_assets(
    exporter: StaticApiExporter,
    db,
    *,
    strategy_decisions: dict[str, dict[str, Any]] | None = None,
    strategy_as_of: str | None = None,
    require_toolkit: bool = False,
) -> dict[str, Any]:
    """Export the one market-wide ETF contract plus one diff per tracked ETF."""
    exporter.safe(
        "/api/etf/status",
        lambda: etf_data_status(db),
        fallback={"needs_load": False, "can_compare": False},
    )
    overview = exporter.safe(
        "/api/etf/overview",
        lambda: {"items": etf_overview(db)},
        fallback={"items": []},
    )
    exporter.safe(
        "/api/etf/overview?only_active=true",
        lambda: {"items": etf_overview(db, only_active=True)},
        fallback={"items": []},
    )
    exporter.safe(
        "/api/etf/overview?only_active=false",
        lambda: {"items": etf_overview(db, only_active=False)},
        fallback={"items": []},
    )
    recommendations = exporter.safe(
        "/api/etf/recommendations",
        lambda: etf_recommendations(
            db,
            strategy_decisions=strategy_decisions,
            strategy_as_of=strategy_as_of,
            limit=0,
        ),
        fallback={"count": 0, "items": [], "market_context": {"label": "資料不足"}},
    )
    toolkit = exporter.safe(
        "/api/etf/toolkit",
        lambda: etf_toolkit_payload(db),
        fallback={
            "version": 1,
            "as_of": None,
            "availability": {},
            "performance": {"items": []},
            "similarity": {"pairs": []},
            "dividend_calendar": {"status": "unavailable", "items": []},
            "retirement_calculator": {"items": []},
        },
    )
    if require_toolkit:
        toolkit_entry = next(
            (
                entry
                for entry in reversed(exporter.urls)
                if isinstance(entry, dict) and entry.get("url") == "/api/etf/toolkit"
            ),
            None,
        )
        performance = toolkit.get("performance") if isinstance(toolkit, dict) else None
        dividend = toolkit.get("dividend_calendar") if isinstance(toolkit, dict) else None
        freshness = performance.get("freshness") if isinstance(performance, dict) else None
        raw_items = performance.get("items") if isinstance(performance, dict) else None
        items = list(raw_items) if isinstance(raw_items, list) else []
        tracked = _strict_nonneg_int(dividend.get("tracked_etf_count")) if isinstance(dividend, dict) else None
        covered = _strict_nonneg_int(dividend.get("covered_etf_count")) if isinstance(dividend, dict) else None
        if (
            not isinstance(toolkit_entry, dict)
            or toolkit_entry.get("source") == "fallback"
            or not isinstance(freshness, dict)
            or freshness.get("ok") is not True
            or not items
            or tracked is None
            or tracked <= 0
            or len(items) != tracked
            or not isinstance(dividend, dict)
            or dividend.get("status") != "ready"
            or covered is None
            or covered != tracked
        ):
            error = (
                str(toolkit_entry.get("error") or "")
                if isinstance(toolkit_entry, dict)
                else "missing static manifest entry"
            )
            raise RuntimeError(
                "production ETF toolkit static contract failed: "
                f"source={(toolkit_entry or {}).get('source') if isinstance(toolkit_entry, dict) else 'missing'}, "
                f"items={len(items)}, tracked={tracked}, "
                f"price_current={(freshness or {}).get('ok') is True if isinstance(freshness, dict) else False}, "
                f"dividend_status={dividend.get('status') if isinstance(dividend, dict) else 'missing'}"
                + (f", error={error}" if error else "")
            )
    for days in (1, 5, 20, 60):
        for only_active in (True, False):
            active_text = str(only_active).lower()
            exporter.safe(
                f"/api/etf/flow-ranking?days={days}&only_active={active_text}",
                lambda days=days, only_active=only_active: stock_flow_ranking(
                    db,
                    days=days,
                    only_active=only_active,
                ),
                fallback={"buys": [], "sells": []},
            )
    exporter.safe(
        "/api/etf/top-holdings",
        lambda: etf_top_holdings_ranking(db, only_active=True, limit=50),
        fallback={"items": []},
    )
    exporter.safe(
        "/api/etf/top-holdings?only_active=false",
        lambda: etf_top_holdings_ranking(db, only_active=False, limit=50),
        fallback={"items": []},
    )
    for only_active in (True, False):
        active_text = str(only_active).lower()
        exporter.safe(
            f"/api/etf/daily-changes?only_active={active_text}",
            lambda only_active=only_active: daily_etf_changes(
                db,
                only_active=only_active,
                limit=200,
            ),
            fallback={"items": []},
        )

    for row in overview.get("items") or []:
        etf_id = str(row.get("etf_id") or row.get("stock_id") or "").strip()
        if etf_id:
            exporter.safe(
                f"/api/etf/{etf_id}/diff",
                lambda etf_id=etf_id: etf_holdings_diff(db, etf_id),
                fallback={"items": []},
            )
    return recommendations


def latest_as_of(db) -> date:
    from backend.services.scheduled_refresh import taipei_today

    return latest_kline_date(db) or taipei_today()


def empty_etf_exposure(stock_id: str) -> dict[str, Any]:
    return empty_etf_exposure_payload(stock_id)


def _optional_finite_float(value: Any) -> float | None:
    if value is None or _is_bool_like(value):
        return None
    try:
        fv = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return fv if math.isfinite(fv) else None


def _finite_float(value: Any, default: float = 0.0) -> float:
    parsed = _optional_finite_float(value)
    return parsed if parsed is not None else default


def preload_etf_exposure_by_stock(db) -> dict[str, dict[str, Any]] | None:
    """Preload reverse ETF exposure for every held or recently exited stock in one bulk CTE.

    Matches `backend.services.etf_holdings_loader.stock_etf_exposure` 1-to-1
    while reducing tens of thousands of per-stock queries down to a single bulk
    query. Returns None when `etf_holdings` has no snapshots or is unavailable
    so callers preserve the empty-database shape of `stock_etf_exposure`.
    """
    try:
        has_rows = db.execute(text("SELECT 1 FROM etf_holdings LIMIT 1")).fetchone()
    except Exception:
        db.rollback()
        return None
    if has_rows is None:
        return None

    scoped_ids = _scoped_etf_ids(db)
    if scoped_ids == []:
        return {}
    scoped_where = "WHERE etf_id IN :scoped_ids" if scoped_ids is not None else ""
    params: dict[str, Any] = {"scoped_ids": scoped_ids} if scoped_ids is not None else {}

    try:
        stmt = text(
            f"""
            WITH etf_dates AS (
              SELECT etf_id, date,
                     ROW_NUMBER() OVER (PARTITION BY etf_id ORDER BY date DESC) AS rn
              FROM (SELECT DISTINCT etf_id, date FROM etf_holdings {scoped_where}) d
            ), latest_pair AS (
              SELECT etf_id,
                     MAX(CASE WHEN rn = 1 THEN date END) AS cur_date,
                     MAX(CASE WHEN rn = 2 THEN date END) AS prev_date
              FROM etf_dates
              WHERE rn <= 2
              GROUP BY etf_id
            )
            SELECT 'current' AS row_kind,
                   h.stock_id, h.etf_id, b.name, b.is_active, lp.cur_date, lp.prev_date,
                   h.weight_pct AS cur_weight_pct, h.shares AS cur_shares,
                   p.weight_pct AS prev_weight_pct, p.shares AS prev_shares
            FROM latest_pair lp
            JOIN etf_holdings h
              ON h.etf_id = lp.etf_id AND h.date = lp.cur_date
            JOIN etf_basic b ON b.etf_id = h.etf_id
            LEFT JOIN etf_holdings p
              ON p.etf_id = lp.etf_id AND p.date = lp.prev_date AND p.stock_id = h.stock_id

            UNION ALL

            SELECT 'exit' AS row_kind,
                   p.stock_id, p.etf_id, b.name, b.is_active, lp.cur_date, lp.prev_date,
                   NULL AS cur_weight_pct, NULL AS cur_shares,
                   p.weight_pct AS prev_weight_pct, p.shares AS prev_shares
            FROM latest_pair lp
            JOIN etf_holdings p
              ON p.etf_id = lp.etf_id AND p.date = lp.prev_date
            JOIN etf_basic b ON b.etf_id = p.etf_id
            LEFT JOIN etf_holdings h
              ON h.etf_id = lp.etf_id AND h.date = lp.cur_date AND h.stock_id = p.stock_id
            WHERE lp.prev_date IS NOT NULL
              AND lp.prev_date < lp.cur_date
              AND h.stock_id IS NULL
            """
        )
        if scoped_ids is not None:
            stmt = stmt.bindparams(bindparam("scoped_ids", expanding=True))
        rows = db.execute(stmt, params).fetchall()
    except Exception:
        db.rollback()
        return None

    items_by_stock: dict[str, list[dict[str, Any]]] = {}
    exits_by_stock: dict[str, list[dict[str, Any]]] = {}
    for (
        row_kind,
        sid,
        eid,
        name,
        is_active,
        cur_d,
        prev_d,
        cur_wt_raw,
        cur_sh_raw,
        prev_wt_raw,
        prev_sh_raw,
    ) in rows:
        if sid is None:
            continue
        sid_s = str(sid)
        if row_kind == "current":
            cur_sh = _finite_float(cur_sh_raw, 0.0)
            weight_clean = _optional_finite_float(cur_wt_raw)
            if prev_d is not None:
                prev_sh = _finite_float(prev_sh_raw, 0.0)
                raw_diff = cur_sh - prev_sh
                change_shares: float | None = raw_diff if math.isfinite(raw_diff) else None
            else:
                change_shares = None
            items_by_stock.setdefault(sid_s, []).append(
                {
                    "etf_id": str(eid),
                    "etf_name": name,
                    "is_active": bool(is_active),
                    "as_of": str(cur_d),
                    "weight_pct": weight_clean,
                    "shares": cur_sh,
                    "change_shares": change_shares,
                }
            )
        else:
            raw_prev_wt = _optional_finite_float(prev_wt_raw)
            raw_prev_sh = _optional_finite_float(prev_sh_raw)
            prev_wt_clean = (
                raw_prev_wt if (raw_prev_wt is not None and raw_prev_wt >= 0.0) else None
            )
            prev_sh_clean = (
                raw_prev_sh if (raw_prev_sh is not None and raw_prev_sh >= 0.0) else None
            )
            change_sh: float | None = (
                (0.0 if prev_sh_clean == 0.0 else -prev_sh_clean)
                if prev_sh_clean is not None and math.isfinite(-prev_sh_clean)
                else None
            )
            change_wt: float | None = (
                (0.0 if prev_wt_clean == 0.0 else -prev_wt_clean)
                if prev_wt_clean is not None and math.isfinite(-prev_wt_clean)
                else None
            )
            exits_by_stock.setdefault(sid_s, []).append(
                {
                    "etf_id": str(eid),
                    "etf_name": name,
                    "is_active": bool(is_active),
                    "prev_date": str(prev_d),
                    "cur_date": str(cur_d),
                    "prev_weight_pct": prev_wt_clean,
                    "prev_shares": prev_sh_clean,
                    "change_shares": change_sh,
                    "change_weight_pct": change_wt,
                }
            )

    out: dict[str, dict[str, Any]] = {}
    for sid_s in sorted(set(items_by_stock) | set(exits_by_stock)):
        out[sid_s] = build_stock_etf_exposure(
            sid_s,
            items_by_stock.get(sid_s, []),
            exits_by_stock.get(sid_s, []),
        )
    return out


def prepare_taiwan_export_context(db) -> dict[str, Any]:
    """Preload compact market-wide maps once before the per-stock export loop."""
    from backend.services.derivatives_loader import preload_derivatives_cache
    from backend.services.stock_theme import preload_stock_themes
    from backend.services.warrant_flow import preload_warrant_flow_cache

    stock_names: dict[str, str | None] = {}
    for row in db.execute(text("SELECT stock_id, name FROM stock_basic")).fetchall():
        sid = str(row[0] or "").strip()
        if sid:
            stock_names[sid] = str(row[1]) if row[1] else None

    valuation_tiers: dict[str, str | None] = {}
    valuation_as_of_by_stock: dict[str, str | None] = {}
    try:
        for row in db.execute(text("SELECT stock_id, tier, as_of FROM valuation_snapshot")).fetchall():
            sid = str(row[0] or "").strip()
            if sid:
                valuation_tiers[sid] = str(row[1]) if row[1] else None
                valuation_as_of_by_stock[sid] = str(row[2]) if row[2] else None
    except Exception:
        db.rollback()
        try:
            for row in db.execute(text("SELECT stock_id, tier FROM valuation_snapshot")).fetchall():
                sid = str(row[0] or "").strip()
                if sid:
                    valuation_tiers[sid] = str(row[1]) if row[1] else None
        except Exception:
            db.rollback()

    daily_chip_stock_ids: set[str] = set()
    try:
        for (sid,) in db.execute(text("SELECT DISTINCT stock_id FROM daily_chip")).fetchall():
            if sid:
                daily_chip_stock_ids.add(str(sid))
    except Exception:
        db.rollback()

    return {
        "stock_names": stock_names,
        "valuation_tiers": valuation_tiers,
        "valuation_as_of_by_stock": valuation_as_of_by_stock,
        "stock_themes": preload_stock_themes(db),
        "daily_chip_stock_ids": daily_chip_stock_ids,
        "derivatives_cache": preload_derivatives_cache(db),
        "warrant_cache": preload_warrant_flow_cache(db),
        "etf_exposure_by_stock": preload_etf_exposure_by_stock(db),
        "branch_nature_base_cache": load_branch_nature_cache(db),
        "branch_nature_cache_by_as_of": {},
        "branch_nature_cache_lock": threading.Lock(),
        "valuation_export_cache": prepare_valuation_export_cache(db),
    }


def stock_theme_or_none(db, stock_id: str) -> dict[str, Any] | None:
    try:
        return get_stock_theme(db, stock_id)
    except Exception:
        return None


def stock_kline_payload(db, stock_id: str, *, limit: int, tf: str) -> dict[str, Any]:
    bars = get_kline_series(db, stock_id, limit=limit, tf=tf)
    metadata = get_kline_metadata(db, stock_id)
    val_row = None
    if not metadata["is_global"]:
        val_row = db.execute(
            text("SELECT tier FROM valuation_snapshot WHERE stock_id=:sid"),
            {"sid": stock_id},
        ).fetchone()
    return {
        "stock_id": stock_id.upper() if metadata["is_global"] else stock_id,
        "name": get_stock_name(db, stock_id),
        **metadata,
        "tf": tf.upper(),
        "count": len(bars),
        "theme": None if metadata["is_global"] else stock_theme_or_none(db, stock_id),
        "valuation_tier": str(val_row[0]) if val_row and val_row[0] else None,
        "bars": bars,
    }


def collect_stock_ids(*payloads: Any, limit: int = 80) -> list[str]:
    ids: list[str] = ["2330"]

    def visit(obj: Any) -> None:
        if isinstance(obj, dict):
            sid = str(obj.get("stock_id") or "").strip()
            if sid:
                ids.append(sid)
            for key in ("items", "rising_storm", "high_risk", "seven_factors_top", "next_day_pressure", "swing_main"):
                visit(obj.get(key))
            for key in ("sections", "weighted_rankings"):
                visit(obj.get(key))
        elif isinstance(obj, list):
            for x in obj:
                visit(x)

    for payload in payloads:
        visit(payload)
    return list(dict.fromkeys(ids))[:limit]


def all_market_stock_ids(db) -> list[str]:
    """Stocks with at least one valid positive OHLCV K-line, suitable for a static chart route."""
    rows = db.execute(
        text(
            f"""
            SELECT DISTINCT s.stock_id
            FROM stock_basic s
            JOIN kline_technical k ON k.stock_id = s.stock_id
            WHERE {FOUR_DIGIT_STOCK_SQL.replace('stock_id', 's.stock_id')}
              AND k.open IS NOT NULL AND typeof(k.open) IN ('integer', 'real') AND k.open > 0 AND k.open < 9e999
              AND k.high IS NOT NULL AND typeof(k.high) IN ('integer', 'real') AND k.high > 0 AND k.high < 9e999
              AND k.low IS NOT NULL AND typeof(k.low) IN ('integer', 'real') AND k.low > 0 AND k.low < 9e999
              AND k.close IS NOT NULL AND typeof(k.close) IN ('integer', 'real') AND k.close > 0 AND k.close < 9e999
              AND k.volume IS NOT NULL AND typeof(k.volume) IN ('integer', 'real') AND k.volume > 0 AND k.volume < 9e999
            ORDER BY CAST(s.stock_id AS INTEGER)
            """
        )
    ).fetchall()
    return [str(r[0]) for r in rows if r and r[0]]


def all_global_stock_symbols(db=None) -> list[str]:
    """Configured overseas equity leaders expected to have static K-lines.

    The industry-chain taxonomy is the authority.  Do not derive this universe
    from the cache: a cold or partially refreshed cache would otherwise make a
    missing leader disappear from both the export and its coverage gates.
    ``listed_global_leader_symbols()`` centrally preserves the Taiwan-duplicate
    and commodity-futures exclusions.
    """
    del db  # Kept for backwards-compatible call sites.
    return sorted({str(symbol).strip().upper() for symbol in listed_global_leader_symbols() if str(symbol).strip()})


def cached_global_stock_symbols(db, expected_symbols: list[str] | None = None) -> list[str]:
    """Configured overseas leaders with at least one row in the SQLite cache."""
    expected = {
        str(symbol).strip().upper()
        for symbol in (expected_symbols if expected_symbols is not None else all_global_stock_symbols())
        if str(symbol).strip()
    }
    if not expected or not inspect(db.get_bind()).has_table("global_indicator_kline"):
        return []
    rows = db.execute(text("SELECT DISTINCT symbol FROM global_indicator_kline")).fetchall()
    cached = {
        str(row[0]).strip().upper()
        for row in rows
        if row and row[0] and str(row[0]).strip().upper() in expected
    }
    return sorted(cached)


def validate_global_stock_cache_coverage(
    expected_symbols: list[str],
    cached_symbols: list[str],
    *,
    enforce: bool = True,
) -> dict[str, Any]:
    """Block a cold/partial overseas cache using the same 2% deploy tolerance."""
    expected = {str(symbol).strip().upper() for symbol in expected_symbols if str(symbol).strip()}
    cached = {str(symbol).strip().upper() for symbol in cached_symbols if str(symbol).strip()}
    missing = sorted(expected - cached)
    allowed = max(1, math.ceil(len(expected) * 0.02)) if expected else 0
    if enforce and len(missing) > allowed:
        raise RuntimeError(
            f"static global cache coverage failed: {len(missing)}/{len(expected)} configured symbols "
            f"missing from global_indicator_kline (allowed {allowed}); samples={missing[:5]}"
        )
    return {
        "configured_global_stock_count": len(expected),
        "cached_global_stock_count": len(expected & cached),
        "global_cache_missing_stock_count": len(missing),
        "global_cache_missing_stock_allowed": allowed,
        "global_cache_gate_enforced": bool(enforce),
    }


def validate_static_analysis_coverage(exporter: StaticApiExporter, stock_count: int) -> dict[str, int]:
    """Block deployment when per-stock analysis generation has degraded beyond a small tolerance."""
    fallbacks = [
        entry
        for entry in exporter.urls
        if entry.get("source") == "fallback"
        and str(entry.get("url") or "").startswith("/api/stocks/")
        and str(entry.get("url") or "").endswith("/analysis")
    ]
    allowed = max(5, math.ceil(max(stock_count, 0) * 0.01))
    if stock_count >= 100 and len(fallbacks) > allowed:
        samples = "; ".join(
            f"{entry.get('url')}: {entry.get('error', 'unknown error')}"
            for entry in fallbacks[:3]
        )
        raise RuntimeError(
            f"static analysis coverage failed: {len(fallbacks)}/{stock_count} fallbacks "
            f"(allowed {allowed}); {samples}"
        )
    return {"analysis_fallback_count": len(fallbacks), "analysis_fallback_allowed": allowed}


def validate_market_stock_universe(
    stock_ids: list[str],
    *,
    minimum: int = 0,
    required_stock_ids: list[str] | None = None,
) -> dict[str, Any]:
    normalized = {str(stock_id).strip().upper() for stock_id in stock_ids if str(stock_id).strip()}
    required = {str(stock_id).strip().upper() for stock_id in (required_stock_ids or []) if str(stock_id).strip()}
    missing = sorted(required - normalized)
    if minimum > 0 and len(normalized) < minimum:
        raise RuntimeError(f"static market universe too small: {len(normalized)} stocks (minimum {minimum})")
    if missing:
        raise RuntimeError(f"static market universe missing required stocks: {', '.join(missing)}")
    return {
        "market_stock_count": len(normalized),
        "market_stock_minimum": max(0, int(minimum)),
        "required_stock_ids": sorted(required),
    }


def validate_static_kline_coverage(
    exporter: StaticApiExporter,
    stock_count: int,
    global_symbols: list[str] | None = None,
    *,
    enforce_global: bool = True,
) -> dict[str, int]:
    global_ids = {str(symbol).upper() for symbol in (global_symbols or [])}
    affected_tw: set[str] = set()
    affected_global: set[str] = set()
    for entry in exporter.urls:
        url = str(entry.get("url") or "")
        if not url.startswith("/api/stocks/") or "/kline?" not in url:
            continue
        if entry.get("source") != "fallback" and not entry.get("empty"):
            continue
        symbol = url.split("/api/stocks/", 1)[1].split("/kline?", 1)[0].upper()
        (affected_global if symbol in global_ids else affected_tw).add(symbol)
    allowed_tw = max(5, math.ceil(max(stock_count, 0) * 0.01))
    allowed_global = max(1, math.ceil(len(global_ids) * 0.02)) if global_ids else 0
    if stock_count >= 100 and len(affected_tw) > allowed_tw:
        raise RuntimeError(
            f"static K-line coverage failed: {len(affected_tw)}/{stock_count} Taiwan symbols "
            f"empty/fallback (allowed {allowed_tw}); samples={sorted(affected_tw)[:5]}"
        )
    if enforce_global and global_ids and len(affected_global) > allowed_global:
        raise RuntimeError(
            f"static global K-line coverage failed: {len(affected_global)}/{len(global_ids)} symbols "
            f"empty/fallback (allowed {allowed_global}); samples={sorted(affected_global)[:5]}"
        )
    return {
        "kline_affected_stock_count": len(affected_tw),
        "kline_affected_stock_allowed": allowed_tw,
        "global_kline_affected_stock_count": len(affected_global),
        "global_kline_affected_stock_allowed": allowed_global,
        "global_kline_gate_enforced": bool(enforce_global),
    }


def validate_required_stock_assets(
    exporter: StaticApiExporter,
    required_stock_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Require every explicitly named regression stock to have all four static assets."""
    required = [
        str(stock_id).strip().upper()
        for stock_id in (required_stock_ids or [])
        if str(stock_id).strip()
    ]
    by_url = {str(entry.get("url") or ""): entry for entry in exporter.urls}
    failures: list[str] = []
    for stock_id in dict.fromkeys(required):
        expected_urls = [
            f"/api/stocks/{stock_id}/kline?limit=360&tf=D",
            f"/api/stocks/{stock_id}/kline?limit=200&tf=W",
            f"/api/stocks/{stock_id}/kline?limit=120&tf=M",
            f"/api/stocks/{stock_id}/analysis",
        ]
        for url in expected_urls:
            entry = by_url.get(url)
            if entry is None:
                failures.append(f"{url}: missing")
            elif entry.get("source") == "fallback":
                failures.append(f"{url}: fallback ({entry.get('error', 'unknown error')})")
            elif "/kline?" in url and entry.get("empty"):
                failures.append(f"{url}: empty")
    if failures:
        raise RuntimeError(
            "required stock static assets failed: " + "; ".join(failures[:8])
        )
    return {
        "required_stock_asset_ids": list(dict.fromkeys(required)),
        "required_stock_asset_count": len(dict.fromkeys(required)) * 4,
    }


def validate_static_asset_completeness(
    exporter: StaticApiExporter,
    market_stock_ids: list[str],
    global_symbols: list[str] | None = None,
) -> dict[str, int]:
    """Ensure the exporter attempted every contracted per-symbol static URL exactly once."""
    actual_counts: dict[str, int] = {}
    for entry in exporter.urls:
        url = str(entry.get("url") or "")
        actual_counts[url] = actual_counts.get(url, 0) + 1

    expected: list[str] = []
    for stock_id in dict.fromkeys(str(value).strip() for value in market_stock_ids if str(value).strip()):
        expected.extend(
            [
                f"/api/stocks/{stock_id}/kline?limit=360&tf=D",
                f"/api/stocks/{stock_id}/kline?limit=200&tf=W",
                f"/api/stocks/{stock_id}/kline?limit=120&tf=M",
                f"/api/stocks/{stock_id}/analysis",
            ]
        )
    for symbol in dict.fromkeys(str(value).strip().upper() for value in (global_symbols or []) if str(value).strip()):
        expected.extend(
            [
                f"/api/stocks/{symbol}/kline?limit=360&tf=D",
                f"/api/stocks/{symbol}/kline?limit=200&tf=W",
                f"/api/stocks/{symbol}/kline?limit=120&tf=M",
            ]
        )

    missing = [url for url in expected if actual_counts.get(url, 0) == 0]
    duplicates = [url for url in expected if actual_counts.get(url, 0) > 1]
    if missing or duplicates:
        details: list[str] = []
        if missing:
            details.append(f"missing={missing[:5]}")
        if duplicates:
            details.append(f"duplicates={duplicates[:5]}")
        raise RuntimeError("static per-symbol asset completeness failed: " + "; ".join(details))
    return {
        "expected_taiwan_stock_asset_count": len(dict.fromkeys(market_stock_ids)) * 4,
        "expected_global_stock_asset_count": len(dict.fromkeys(global_symbols or [])) * 3,
    }


def validate_strategy_lab_payload(
    payload: Any,
    stock_count: int,
    expected_stock_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Do not publish a large market with a missing or empty validation snapshot."""
    if stock_count < 100:
        status_small = str(payload.get("status") or "small_dataset") if isinstance(payload, dict) else "small_dataset"
        return {"strategy_lab_status": status_small}
    if not isinstance(payload, dict):
        raise RuntimeError("strategy lab payload must be a JSON object")
    status = str(payload.get("status") or "")
    raw_variants = payload.get("variants")
    if raw_variants is not None and not isinstance(raw_variants, list):
        raise RuntimeError("strategy lab variants must be a JSON list")
    variants = list(raw_variants or [])
    if any(not isinstance(item, dict) for item in variants):
        raise RuntimeError("strategy lab variants must contain JSON objects")
    ready_variant_items: list[dict[str, Any]] = []
    for item in variants:
        metrics = item.get("metrics")
        if metrics is not None and not isinstance(metrics, dict):
            raise RuntimeError("strategy lab variant metrics must be a JSON object")
        if (_strict_nonneg_int((metrics or {}).get("sample_count")) or 0) >= 30:
            ready_variant_items.append(item)
    ready_variants = len(ready_variant_items)
    raw_families = payload.get("families")
    if raw_families is not None and not isinstance(raw_families, list):
        raise RuntimeError("strategy lab families must be a JSON list")
    families = list(raw_families or [])
    if any(not isinstance(item, dict) for item in families):
        raise RuntimeError("strategy lab families must contain JSON objects")
    ready_family_ids: set[str] = set()
    family_ids: set[str] = set()
    for item in families:
        metrics = item.get("metrics")
        if metrics is not None and not isinstance(metrics, dict):
            raise RuntimeError("strategy lab family metrics must be a JSON object")
        fam = item.get("family")
        if fam:
            fam_s = str(fam)
            family_ids.add(fam_s)
            if (_strict_nonneg_int((metrics or {}).get("sample_count")) or 0) >= 30:
                ready_family_ids.add(fam_s)
    missing_families = sorted(EXPECTED_STRATEGY_FAMILIES - family_ids)
    extra_families = sorted(family_ids - EXPECTED_STRATEGY_FAMILIES)
    duplicate_families = len(families) != len(family_ids)
    raw_decisions = payload.get("stock_decisions")
    if raw_decisions is not None and not isinstance(raw_decisions, list):
        raise RuntimeError("strategy lab stock_decisions must be a JSON list")
    decisions = list(raw_decisions or [])
    if any(not isinstance(item, dict) for item in decisions):
        raise RuntimeError("strategy lab stock_decisions must contain JSON objects")
    expected_ids = {
        str(stock_id).strip().upper()
        for stock_id in (expected_stock_ids or [])
        if str(stock_id).strip()
    }
    decisions_by_stock: dict[str, dict[str, Any]] = {}
    seen_decision_ids: set[str] = set()
    duplicate_decision_ids: list[str] = []
    for item in decisions:
        raw_sid = item.get("stock_id")
        if isinstance(raw_sid, str):
            stock_id = raw_sid.strip().upper()
        elif isinstance(raw_sid, int) and not isinstance(raw_sid, bool):
            stock_id = str(raw_sid)
        else:
            stock_id = ""
        if stock_id:
            if stock_id in seen_decision_ids:
                duplicate_decision_ids.append(stock_id)
            else:
                seen_decision_ids.add(stock_id)
            if not expected_ids or stock_id in expected_ids:
                decisions_by_stock[stock_id] = item
    duplicate_decisions = bool(duplicate_decision_ids)
    decision_count = (
        len(decisions_by_stock)
        if decisions
        else (_strict_nonneg_int(payload.get("decision_count")) or 0)
    )
    allowed_decision_gaps = max(5, math.ceil(stock_count * 0.01))
    minimum_decisions = max(0, stock_count - allowed_decision_gaps)
    valid_market_views = 0
    quarantined_decisions = 0
    unsafe_quarantined: list[str] = []

    def _inspect_decision_item(item: dict[str, Any]) -> tuple[bool, bool, bool]:
        raw_view = item.get("market_view")
        if raw_view is not None and not isinstance(raw_view, dict):
            raise RuntimeError("strategy lab stock_decision market_view must be a JSON object")
        view = raw_view or {}
        score = view.get("score")
        coverage = view.get("coverage_ratio")
        if _is_bool_like(score) or _is_bool_like(coverage):
            score_valid = coverage_valid = False
        else:
            try:
                score_f = float(score)
                coverage_f = float(coverage)
                score_valid = math.isfinite(score_f) and -100 <= score_f <= 100
                coverage_valid = math.isfinite(coverage_f) and 0 <= coverage_f <= 1
            except (TypeError, ValueError, OverflowError):
                score_valid = coverage_valid = False
        stance = view.get("stance")
        mv_valid = isinstance(stance, str) and stance in {"bullish", "bearish"} and score_valid and coverage_valid

        raw_rq = item.get("research_quality")
        if raw_rq is not None and not isinstance(raw_rq, dict):
            raise RuntimeError("strategy lab stock_decision research_quality must be a JSON object")
        raw_vq = view.get("quality")
        if raw_vq is not None and not isinstance(raw_vq, dict):
            raise RuntimeError("strategy lab market_view quality must be a JSON object")
        view_quality_status = view.get("quality_status")
        rq_status = raw_rq.get("status") if raw_rq is not None else None
        vq_status = raw_vq.get("status") if raw_vq is not None else None
        is_quarantined = (
            view_quality_status == "quarantined"
            or rq_status == "quarantined"
            or vq_status == "quarantined"
        )
        is_unsafe = False
        if is_quarantined:
            raw_entry = item.get("entry")
            raw_exit = item.get("exit")
            if (raw_entry is not None and not isinstance(raw_entry, dict)) or (
                raw_exit is not None and not isinstance(raw_exit, dict)
            ):
                is_unsafe = True
            else:
                entry = raw_entry or {}
                exit_plan = raw_exit or {}
                entry_range = entry.get("range")
                exit_targets = exit_plan.get("targets")
                quality_statuses_consistent = (
                    view_quality_status == "quarantined"
                    and (raw_rq is not None or raw_vq is not None)
                    and (raw_rq is None or rq_status == "quarantined")
                    and (raw_vq is None or vq_status == "quarantined")
                )
                if (
                    not quality_statuses_consistent
                    or item.get("decision") != "wait_for_signal"
                    or item.get("is_active_signal") is not False
                    or (isinstance(entry_range, list) and len(entry_range) > 0)
                    or (entry_range is not None and not isinstance(entry_range, list))
                    or exit_plan.get("stop") is not None
                    or (isinstance(exit_targets, list) and len(exit_targets) > 0)
                    or (exit_targets is not None and not isinstance(exit_targets, list))
                    or view.get("confidence") != "low"
                ):
                    is_unsafe = True
        return mv_valid, is_quarantined, is_unsafe

    # Inspect every raw decision row so duplicate or out-of-universe entries can never shadow unsafe plans.
    for item in decisions:
        _, _, is_unsafe = _inspect_decision_item(item)
        if is_unsafe:
            unsafe_quarantined.append(str(item.get("stock_id") or "unknown"))

    for item in decisions_by_stock.values():
        mv_valid, is_quarantined, _ = _inspect_decision_item(item)
        if mv_valid:
            valid_market_views += 1
        if is_quarantined:
            quarantined_decisions += 1

    invalid_market_views = max(decision_count - valid_market_views, 0)
    raw_policy = payload.get("evidence_policy")
    if raw_policy is not None and not isinstance(raw_policy, dict):
        raise RuntimeError("strategy lab evidence_policy must be a JSON object")
    evidence_policy = dict(raw_policy or {})
    actionable_long_family_count = (
        _strict_nonneg_int(evidence_policy.get("actionable_long_family_count")) or 0
    )
    if (
        status != "ready"
        or ready_variants < 4
        or len(ready_family_ids) < 4
        or actionable_long_family_count < 1
        or missing_families
        or extra_families
        or duplicate_families
        or duplicate_decisions
        or decision_count < minimum_decisions
        or invalid_market_views > allowed_decision_gaps
        or unsafe_quarantined
    ):
        raise RuntimeError(
            "strategy lab coverage failed: "
            f"status={status or 'missing'}, ready_variants={ready_variants}, ready_families={len(ready_family_ids)}, "
            f"actionable_long_families={actionable_long_family_count}, "
            f"missing_families={missing_families}, extra_families={extra_families}, "
            f"duplicate_families={duplicate_families}, duplicate_decisions={duplicate_decisions}, "
            f"decisions={decision_count}/{stock_count} "
            f"(minimum {minimum_decisions}), valid_market_views={valid_market_views}/{decision_count}, "
            f"unsafe_quarantined={unsafe_quarantined[:5]}"
        )
    return {
        "strategy_lab_status": status,
        "strategy_lab_ready_variants": ready_variants,
        "strategy_lab_family_count": len(ready_family_ids),
        "strategy_lab_family_ids": sorted(family_ids),
        "strategy_lab_current_count": _strict_nonneg_int((payload or {}).get("current_count")) or 0,
        "strategy_lab_actionable_long_family_count": actionable_long_family_count,
        "strategy_lab_decision_count": decision_count,
        "strategy_lab_market_view_count": valid_market_views,
        "strategy_lab_quarantined_decision_count": quarantined_decisions,
    }


def stock_kline_payload_from_daily(
    db,
    stock_id: str,
    *,
    daily_bars: list[dict[str, Any]],
    limit: int,
    tf: str,
    metadata: dict[str, Any],
    name: str,
    theme: dict[str, Any] | None,
    valuation_tier: str | None,
) -> dict[str, Any]:
    bars = aggregate_kline_bars(daily_bars, tf, limit=limit)
    return {
        "stock_id": stock_id.upper() if metadata["is_global"] else stock_id,
        "name": name,
        **metadata,
        "tf": tf.upper(),
        "count": len(bars),
        "theme": None if metadata["is_global"] else theme,
        "valuation_tier": valuation_tier,
        "bars": bars,
    }


def stock_analysis_fallback_payload(
    db,
    stock_id: str,
    strategy_decisions: dict[str, Any],
    entry_signal_map: dict[str, Any],
) -> dict[str, Any]:
    try:
        name = get_stock_name(db, stock_id)
    except Exception:
        name = None
    try:
        strategy_decision = integrate_strategy_decision(
            strategy_decisions.get(stock_id),
            entry_signal_map.get(stock_id),
        )
    except Exception:
        strategy_decision = None
    try:
        signal_alignment = build_signal_alignment(
            {},
            {"branches": []},
            strategy_decision,
            valuation={},
        )
    except Exception:
        signal_alignment = {
            "status": "neutral",
            "severity": "none",
            "conflict_code": "none",
            "summary": "策略量價觀點與籌碼資金流未見明顯衝突。",
            "axes": [],
        }
    return {
        "stock_id": stock_id,
        "name": name,
        "valuation": {
            "stock_id": stock_id,
            "snapshot": {},
            "estimates": {},
            "fair_price": None,
            "upside_to_fair_pct": None,
            "current_ps": None,
            "pb_ratio": None,
            "dividend_yield": None,
            "official_pe": None,
            "market_cap_billion": None,
            "peer_pe_percentile": None,
            "revenue_avg_yoy": None,
            "latest_eps_quarter": None,
            "eps_quarters_count": 0,
            "eps_source": None,
            "has_consensus": False,
            "has_catalyst": False,
            "quality_flags": [],
            "pb_reference": None,
            "pe_history": [],
            "revenue_history": [],
            "scenario_valuations": [],
            "catalyst_scenarios": [],
        },
        "chip": {},
        "chip_series": {"items": []},
        "patterns": {"patterns": []},
        "key_branches": {"branches": []},
        "institutional": {"institutions": [], "signals": []},
        "chip_conclusion": {},
        "strategy_decision": strategy_decision,
        "signal_alignment": signal_alignment,
        "etf": empty_etf_exposure_payload(stock_id),
        "derivatives": {"convertible_bonds": [], "stock_futures": [], "interpretation": {}},
        "warrants": {"signal": "no_data"},
        "supply_chain": {
            "company_profile": {
                "summary": "本次靜態匯出未能完成公司介紹，等待下次資料更新。",
                "products": [],
                "positioning": "業務定位待補",
                "status": "taxonomy_fallback",
                "external_reference_summary": "",
                "external_reference_notice": "",
                "external_reference_snapshot": "",
                "external_reference_classifications": [],
                "reference_classifications": [],
                "tpex_reference_classifications": [],
                "tpex_reference_more_count": 0,
                "sources": [],
            },
            "themes": [],
            "profile_source_status": "taxonomy_fallback",
            "tags": [],
            "segments": [],
            "primary_segment": {},
            "active_segment_id": "",
            "external_reference_candidate_count": 0,
            "active_path": [],
            "map_link": "",
            "views": {},
            "upstream": {"segments": [], "stocks": []},
            "peers": {"segments": [], "stocks": []},
            "downstream": {"segments": [], "stocks": []},
            "global_leaders": [],
            "transmission": [],
            "chokepoint": {"score": 0, "evidence": []},
        },
    }


def build_taiwan_stock_export_bundle(
    stock_id: str,
    strategy_decision: dict[str, Any] | None,
    entry_signal: dict[str, Any] | None,
    supply_chain_export_cache,
    db_session=None,
    *,
    export_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute one stock's four static payloads in an isolated read session."""

    worker_started = time.perf_counter()
    owns_session = db_session is None
    db = db_session or SessionLocal()
    result: dict[str, Any] = {
        "stock_id": stock_id,
        "klines": [],
        "analysis": None,
        "analysis_fallback": None,
        "prefetch_error": None,
        "timings": {},
        "analysis_subphases": {},
    }

    def _build_fallback() -> dict[str, Any]:
        return stock_analysis_fallback_payload(
            db,
            stock_id,
            {stock_id: strategy_decision} if strategy_decision else {},
            {stock_id: entry_signal} if entry_signal else {},
        )

    try:
        prefetch_started = time.perf_counter()
        try:
            source_daily_bars = get_kline_series(
                db,
                stock_id,
                limit=2880,
                tf="D",
                is_global=False if export_context is not None else None,
                assume_schema_ready=export_context is not None,
            )
            if export_context is not None:
                metadata = {"is_global": False, "market": "TW", "currency": "TWD"}
                stock_name = export_context["stock_names"].get(stock_id)
                stock_theme = export_context["stock_themes"].get(stock_id)
                valuation_tier = export_context["valuation_tiers"].get(stock_id)
            else:
                metadata = get_kline_metadata(db, stock_id)
                stock_name = get_stock_name(db, stock_id)
                stock_theme = stock_theme_or_none(db, stock_id)
                val_row = db.execute(
                    text("SELECT tier FROM valuation_snapshot WHERE stock_id=:sid"),
                    {"sid": stock_id},
                ).fetchone()
                valuation_tier = str(val_row[0]) if val_row and val_row[0] else None
        except Exception as exc:
            try:
                db.rollback()
            except Exception:
                pass
            result["prefetch_error"] = str(exc)
            result["analysis_fallback"] = _build_fallback()
            return result
        finally:
            result["timings"]["prefetch"] = time.perf_counter() - prefetch_started

        kline_started = time.perf_counter()
        for tf, limit in [("D", 360), ("W", 200), ("M", 120)]:
            try:
                payload = stock_kline_payload_from_daily(
                    db,
                    stock_id,
                    daily_bars=source_daily_bars,
                    limit=limit,
                    tf=tf,
                    metadata=metadata,
                    name=stock_name,
                    theme=stock_theme,
                    valuation_tier=valuation_tier,
                )
                result["klines"].append({"tf": tf, "limit": limit, "payload": payload, "error": None})
            except Exception as exc:
                result["klines"].append({"tf": tf, "limit": limit, "payload": None, "error": str(exc)})
        result["timings"]["klines"] = time.perf_counter() - kline_started

        analysis_started = time.perf_counter()
        analysis_subphases: dict[str, float] = {}
        try:
            integrated_decision = integrate_strategy_decision(strategy_decision, entry_signal)
            result["analysis"] = stock_analysis_payload(
                db,
                stock_id,
                strategy_decision=integrated_decision,
                bars=source_daily_bars[-360:],
                supply_chain_export_cache=supply_chain_export_cache,
                export_context=export_context,
                timings_out=analysis_subphases,
            )
        except Exception as exc:
            try:
                db.rollback()
            except Exception:
                pass
            result["analysis_error"] = str(exc)
            result["analysis_fallback"] = _build_fallback()
        result["timings"]["analysis"] = time.perf_counter() - analysis_started
        result["analysis_subphases"] = analysis_subphases
        return result
    finally:
        result["timings"]["total"] = time.perf_counter() - worker_started
        if owns_session:
            db.close()


def ordered_stock_export_bundles(
    stock_ids: list[str],
    *,
    workers: int,
    producer: Callable[[str], dict[str, Any]],
):
    """Yield bounded parallel results in stock order for deterministic manifests."""

    worker_count = max(1, min(int(workers), 8))
    if worker_count == 1:
        for stock_id in stock_ids:
            yield producer(stock_id)
        return

    iterator = iter(stock_ids)
    with ThreadPoolExecutor(max_workers=worker_count, thread_name_prefix="static-stock") as pool:
        pending: deque[Future] = deque()
        for _ in range(worker_count):
            try:
                pending.append(pool.submit(producer, next(iterator)))
            except StopIteration:
                break
        while pending:
            yield pending.popleft().result()
            try:
                pending.append(pool.submit(producer, next(iterator)))
            except StopIteration:
                pass


def export_static_api(
    out_dir: Path,
    refresh_mode: str,
    skip_refresh: bool,
    *,
    min_stock_count: int = 0,
    required_stock_ids: list[str] | None = None,
    require_production_freshness: bool = False,
    stock_workers: int = 1,
    checkpoint_report: Path | None = None,
) -> dict[str, Any]:
    export_started = time.perf_counter()
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    init_database_schema()
    db = SessionLocal()
    exporter = StaticApiExporter(out_dir)
    refresh_result: dict[str, Any] | None = None
    production_preflight: dict[str, Any] | None = None
    freshness: dict[str, Any] | None = None
    checkpoint_emitted = False

    def _emit_checkpoint(status: str, error: str | None = None) -> None:
        nonlocal checkpoint_emitted
        if checkpoint_report is None:
            return
        try:
            write_export_checkpoint_report(
                db,
                checkpoint_report,
                refresh_mode=refresh_mode,
                status=status,
                preflight=production_preflight,
                freshness=freshness,
                refresh_result=refresh_result,
                error=error,
            )
            checkpoint_emitted = True
        except Exception as cp_exc:
            print(f"[static-export] checkpoint report write failed: {cp_exc}", flush=True)

    try:
        refresh_result, production_preflight = _run_refresh_with_production_preflight(
            db,
            refresh_mode=refresh_mode,
            skip_refresh=skip_refresh,
            require_production_freshness=require_production_freshness,
            progress_cb=lambda msg, pct: print(f"{pct:3d}% {msg}"),
        )

        if require_production_freshness:
            aborted_stage = (
                refresh_result.get("aborted_stage")
                if isinstance(refresh_result, dict)
                else None
            )
            freshness = production_freshness_report(db)
            if aborted_stage:
                mf_latest = (
                    (refresh_result.get("mainforce") or {}).get("latest")
                    if isinstance(refresh_result, dict)
                    else None
                )
                freshness["aborted_stage"] = aborted_stage
                freshness["current_mainforce_run_observed"] = (
                    {
                        key: mf_latest.get(key)
                        for key in (
                            "status",
                            "aborted_before_batch",
                            "source_probe",
                            "reused_verified_snapshot",
                            "verified_target_date",
                            "stocks_requested",
                            "stocks_loaded",
                            "failed_count",
                            "stocks_empty_or_untrusted",
                            "source_date_counts",
                        )
                    }
                    if isinstance(mf_latest, dict)
                    else None
                )
                freshness["persisted_preflight"] = production_preflight
                print(
                    "[static-export] production freshness "
                    + json.dumps(freshness, ensure_ascii=False, default=str),
                    flush=True,
                )
                err_msg = "production freshness gate failed: " + "; ".join(
                    freshness.get("errors") or [f"aborted at {aborted_stage}"]
                )
                _emit_checkpoint("failed", err_msg)
                raise RuntimeError(err_msg)

            try:
                require_current_etf_toolkit_run(
                    refresh_result,
                    refresh_mode=refresh_mode,
                    skip_refresh=skip_refresh,
                )
                current_mainforce_run = require_current_mainforce_run(
                    refresh_result,
                    refresh_mode=refresh_mode,
                    skip_refresh=skip_refresh,
                    final_freshness=freshness,
                )
            except Exception as gate_exc:
                _emit_checkpoint("failed", str(gate_exc))
                raise
            # The 16:20 writer already gates its own current HTTP run. The final
            # deploy treats the persisted same-day snapshot as authority so a
            # transient 17:10 third-party retry failure cannot reject an already
            # verified current cache.
            freshness["current_mainforce_run_observed"] = (
                {
                    key: current_mainforce_run.get(key)
                    for key in (
                        "status",
                        "aborted_before_batch",
                        "source_probe",
                        "reused_verified_snapshot",
                        "verified_target_date",
                        "stocks_considered",
                        "stocks_requested",
                        "stocks_loaded",
                        "persisted_stocks",
                        "persisted_rows",
                        "failed_count",
                        "stocks_empty_or_untrusted",
                        "source_date_counts",
                        "loaded_total",
                        "row_floor_policy",
                        "row_floor_counts",
                        "full_density_stocks",
                        "sparse_valid_stocks",
                        "stocks_below_required_rows",
                        "stocks_retried",
                        "retry_recovered_stocks",
                        "retry_failed_stocks",
                    )
                }
                if current_mainforce_run is not None
                else None
            )
            freshness["persisted_preflight"] = production_preflight
            print(
                "[static-export] production freshness "
                + json.dumps(freshness, ensure_ascii=False, default=str),
                flush=True,
            )
            if not freshness["ok"]:
                err_msg = "production freshness gate failed: " + "; ".join(freshness["errors"])
                _emit_checkpoint("failed", err_msg)
                raise RuntimeError(err_msg)

        as_of = latest_as_of(db)
        health = exporter.record("/api/health", {"status": "ok", "mode": "static", "as_of": str(as_of)})
        ai = exporter.record(
            "/api/ai/availability",
            {"enabled": False, "ok": False, "reason": "static_api_mode"},
        )
        exporter.safe("/api/data/status", lambda: database_status(db), fallback={"categories": [], "coverage": {}})
        exporter.safe(
            "/api/data/coverage/stocks?limit=5000&offset=0",
            lambda: stock_data_coverage(db, limit=5000, offset=0),
            fallback={"total": 0, "items": [], "status_counts": {}},
        )

        rising = exporter.safe(
            "/api/screen/rising?min_volume=1000",
            lambda: {
                "as_of": str(as_of),
                "count": len(
                    items := cached_screen(
                        db,
                        "rising",
                        as_of,
                        {"min_volume": 1000, "use_branch": True},
                        lambda: screening_rising_storm(db, as_of, min_volume=1000, use_branch_for_main=True),
                    )
                ),
                "items": items,
            },
            fallback={"as_of": str(as_of), "count": 0, "items": []},
        )
        high_risk = exporter.safe(
            "/api/screen/high-risk?lookback=5&rise_threshold=10&min_volume=1000",
            lambda: {
                "as_of": str(as_of),
                "count": len(
                    items := cached_screen(
                        db,
                        "high_risk",
                        as_of,
                        {"lookback": 5, "rise_threshold": 10.0, "min_volume": 1000, "use_branch": True},
                        lambda: screening_high_risk(db, as_of, lookback_short=5, rise_threshold_pct=10.0, min_volume=1000, use_branch_for_main=True),
                    )
                ),
                "items": items,
            },
            fallback={"as_of": str(as_of), "count": 0, "items": []},
        )
        seven = exporter.safe(
            "/api/screen/seven-factors?min_volume=1000&min_bull=1",
            lambda: {
                "as_of": str(as_of),
                "count": len(
                    items := [
                        x
                        for x in cached_screen(
                            db,
                            "seven_factors",
                            as_of,
                            {"min_volume": 1000, "consecutive_days": 3, "use_branch": True, "min_bull": 0},
                            lambda: screening_seven_factors(db, as_of, min_volume=1000, use_branch=True),
                        )
                        if x.get("count_bull", 0) >= 1
                    ]
                ),
                "items": items,
            },
            fallback={"as_of": str(as_of), "count": 0, "items": []},
        )
        triple = exporter.safe(
            "/api/screen/triple-confirm?min_volume=1500&breakout_lookback=100&min_industry_breadth=0.35",
            lambda: {
                "as_of": str(as_of),
                "count": len(
                    items := screening_triple_confirmation(
                        db,
                        as_of=as_of,
                        min_volume=1500,
                        breakout_lookback=100,
                        min_industry_breadth=0.35,
                    )
                ),
                "items": items,
            },
            fallback={"as_of": str(as_of), "count": 0, "items": []},
        )
        pressure = exporter.safe(
            "/api/screen/next-day-pressure?min_net_buy=500&min_rise_pct=4&min_volume_ratio=1.8",
            lambda: {
                "as_of": str(as_of),
                "count": len(items := next_day_pressure_stocks(db, as_of, min_net_buy=500, min_rise_pct=4.0, min_volume_ratio=1.8)),
                "items": items,
            },
            fallback={"as_of": str(as_of), "count": 0, "items": []},
        )
        swing = exporter.safe(
            "/api/screen/swing-main?lookback=20&min_net=2000",
            lambda: {
                "as_of": str(as_of),
                "count": len(items := swing_main_stocks(db, as_of, lookback=20, min_net=2000)),
                "items": items,
            },
            fallback={"as_of": str(as_of), "count": 0, "items": []},
        )
        key_branch = exporter.safe(
            "/api/screen/key-branch?lookback=10&min_total_net=50&min_concentration=0.25",
            lambda: {
                "as_of": str(as_of),
                "count": len(items := key_branch_stocks(db, as_of, lookback=10, min_total_net=50, min_concentration=0.25, limit=80)),
                "items": items,
            },
            fallback={"as_of": str(as_of), "count": 0, "items": []},
        )
        dashboard = exporter.safe(
            "/api/dashboard",
            lambda: {
                "as_of": str(as_of),
                "rising_storm": (rising.get("items") or [])[:20],
                "high_risk": (high_risk.get("items") or [])[:20],
                "seven_factors_top": sorted(seven.get("items") or [], key=lambda x: x.get("count_bull", 0), reverse=True)[:15],
                "next_day_pressure": (pressure.get("items") or [])[:15],
                "swing_main": (swing.get("items") or [])[:15],
            },
            fallback={"as_of": str(as_of), "rising_storm": [], "high_risk": [], "seven_factors_top": [], "next_day_pressure": [], "swing_main": []},
        )

        pattern_rankings = exporter.safe(
            "/api/screen/pattern-rankings?top_n=200&force=false&min_volume=0",
            lambda: get_pattern_rankings(db, force=False, top_n=200, min_volume=0),
            fallback={"as_of": str(as_of), "sections": [], "weighted_rankings": []},
        )
        exporter.safe(
            "/api/screen/pattern-rankings/history-dates?limit=60",
            lambda: get_pattern_rank_history_dates(db, limit=60),
            fallback={"items": []},
        )
        exporter.record("/api/patterns/catalog", {"items": get_catalog()})

        valuation_payloads: list[Any] = []
        exporter.safe(
            "/api/valuation?sort=stock_id&direction=asc&limit=5000",
            lambda: {
                "count": len(items := list_valuations(db, sort="stock_id", direction="asc", limit=5000)),
                "items": items,
            },
            fallback={"count": 0, "items": []},
        )
        exporter.safe(
            "/api/valuation/detail-index?quarters=8",
            lambda: valuation_detail_index(db, quarters=8),
            fallback={"count": 0, "quarters": 8, "items": []},
        )
        exporter.safe(
            "/api/valuation/review-queue",
            lambda: valuation_review_queue(db),
            fallback={"count": 0, "items": []},
        )
        strategy_lab = exporter.safe(
            "/api/market/strategy-lab",
            # A deploy follows mutating refresh/audit stages. Always rebuild the
            # single snapshot once so in-place source corrections cannot reuse
            # a same-date cache even if a future watermark misses an edge case.
            lambda: get_strategy_lab_snapshot(db, force=True),
            fallback={"status": "unavailable", "variants": [], "families": [], "current_signals": [], "stock_decisions": []},
        )
        strategy_decisions = {
            str(item.get("stock_id")): item
            for item in (strategy_lab.get("stock_decisions") or strategy_lab.get("current_signals") or [])
            if item.get("stock_id")
        }
        entry_signals = exporter.safe(
            "/api/market/entry-signals?limit=5000",
            lambda: build_entry_signals(
                db,
                as_of=as_of,
                limit=5000,
                strategy_decisions=strategy_decisions,
            ),
            fallback={"count": 0, "items": []},
        )
        entry_signal_map = {
            str(item.get("stock_id")): item
            for item in (entry_signals.get("items") or [])
            if item.get("stock_id")
        }
        exporter.safe(
            "/api/market/supply-chain-map",
            lambda: supply_chain_map_payload(db),
            fallback={"version": 2, "segment_count": 0, "topics": [], "relations": [], "segments": [], "quality": {}},
        )
        exporter.safe(
            "/api/market/stock-index",
            lambda: stock_search_index(db),
            fallback={"count": 0, "items": []},
        )
        for url, kwargs in [
            ("/api/valuation?sort=annual_eps_est&limit=200&min_eps=10", {"min_eps": 10.0}),
            ("/api/valuation?sort=annual_eps_est&limit=200&grade=S", {"grade": "S"}),
            ("/api/valuation?sort=annual_eps_est&limit=200&grade=AA", {"grade": "AA"}),
            ("/api/valuation?sort=annual_eps_est&limit=200&grade=A", {"grade": "A"}),
            ("/api/valuation?sort=annual_eps_est&limit=200&grade=B", {"grade": "B"}),
        ]:
            valuation_payloads.append(
                exporter.safe(
                    url,
                    lambda kwargs=kwargs: {
                        "count": len(items := list_valuations(db, sort="annual_eps_est", limit=200, **kwargs)),
                        "items": items,
                    },
                    fallback={"count": 0, "items": []},
                )
            )

        export_etf_static_assets(
            exporter,
            db,
            strategy_decisions=strategy_decisions,
            strategy_as_of=strategy_lab.get("as_of"),
            require_toolkit=bool(require_production_freshness),
        )

        exporter.safe("/api/themes/stocks?q=&limit=300&offset=0", lambda: list_stock_themes(db, q="", limit=300, offset=0), fallback={"count": 0, "items": []})
        exporter.safe("/api/watchlist", lambda: {"items": list_watchlist(db)}, fallback={"items": []})

        priority_stock_ids = collect_stock_ids(
            dashboard,
            rising,
            high_risk,
            seven,
            triple,
            pressure,
            swing,
            key_branch,
            pattern_rankings,
            *valuation_payloads,
        )
        market_stock_ids = all_market_stock_ids(db)
        universe_quality = validate_market_stock_universe(
            market_stock_ids,
            minimum=max(0, int(min_stock_count)),
            required_stock_ids=required_stock_ids,
        )
        market_stock_set = set(market_stock_ids)
        stock_ids = list(
            dict.fromkeys(
                [
                    *market_stock_ids,
                    *(sid for sid in priority_stock_ids if sid in market_stock_set),
                ]
            )
        )
        exported_stocks = 0
        normalized_stock_workers = max(1, min(int(stock_workers), 8))
        context_started = time.perf_counter()
        supply_chain_export_cache = prepare_supply_chain_export_cache(db)
        taiwan_export_context = prepare_taiwan_export_context(db)
        # Publish schema preparation and the strategy snapshot before worker
        # sessions enter the read-only hot path.
        db.commit()
        context_preload_seconds = time.perf_counter() - context_started
        print(
            f"[static-export] Taiwan context preloaded in {context_preload_seconds:.2f}s",
            flush=True,
        )
        phase_seconds = {"prefetch": 0.0, "klines": 0.0, "analysis": 0.0, "total": 0.0}
        analysis_subphase_seconds = {
            "patterns": 0.0,
            "chip": 0.0,
            "key_branches": 0.0,
            "institutional": 0.0,
            "valuation": 0.0,
            "other": 0.0,
        }

        def produce_stock_bundle(sid: str) -> dict[str, Any]:
            return build_taiwan_stock_export_bundle(
                sid,
                strategy_decisions.get(sid),
                entry_signal_map.get(sid),
                supply_chain_export_cache,
                db_session=db if normalized_stock_workers == 1 else None,
                export_context=taiwan_export_context,
            )

        stock_loop_started = time.perf_counter()
        for bundle in ordered_stock_export_bundles(
            stock_ids,
            workers=normalized_stock_workers,
            producer=produce_stock_bundle,
        ):
            sid = str(bundle["stock_id"])
            analysis_fallback = bundle["analysis_fallback"]
            for phase, value in (bundle.get("timings") or {}).items():
                if phase in phase_seconds:
                    phase_seconds[phase] += float(value or 0)
            for subphase, value in (bundle.get("analysis_subphases") or {}).items():
                if subphase in analysis_subphase_seconds:
                    analysis_subphase_seconds[subphase] += float(value or 0)

            if bundle.get("prefetch_error"):
                exc = bundle["prefetch_error"]
                for tf, limit in [("D", 360), ("W", 200), ("M", 120)]:
                    exporter.fallback(
                        f"/api/stocks/{sid}/kline?limit={limit}&tf={tf}",
                        {"stock_id": sid, "tf": tf, "count": 0, "bars": []},
                        f"stock prefetch failed: {exc}",
                    )
                exporter.fallback(
                    f"/api/stocks/{sid}/analysis",
                    analysis_fallback,
                    f"stock prefetch failed: {exc}",
                )
                exported_stocks += 1
                continue

            for item in bundle.get("klines") or []:
                tf = str(item["tf"])
                limit = int(item["limit"])
                url = f"/api/stocks/{sid}/kline?limit={limit}&tf={tf}"
                if item.get("error"):
                    exporter.fallback(
                        url,
                        {"stock_id": sid, "tf": tf, "count": 0, "bars": []},
                        item["error"],
                    )
                else:
                    exporter.record(url, item["payload"])

            if bundle.get("analysis") is not None:
                exporter.record(f"/api/stocks/{sid}/analysis", bundle["analysis"])
            else:
                exporter.fallback(
                    f"/api/stocks/{sid}/analysis",
                    analysis_fallback,
                    bundle.get("analysis_error") or "stock analysis returned no payload",
                )
            exported_stocks += 1
            if exported_stocks % 100 == 0:
                elapsed = time.perf_counter() - stock_loop_started
                print(
                    f"[static-export] Taiwan stocks {exported_stocks}/{len(stock_ids)} "
                    f"elapsed={elapsed:.1f}s avg={elapsed / exported_stocks:.3f}s/stock "
                    f"workers={normalized_stock_workers} "
                    f"analysis_cpu={phase_seconds['analysis'] / exported_stocks:.3f}s/stock "
                    f"(branches={analysis_subphase_seconds['key_branches'] / exported_stocks:.3f}s "
                    f"val={analysis_subphase_seconds['valuation'] / exported_stocks:.3f}s "
                    f"chip={analysis_subphase_seconds['chip'] / exported_stocks:.3f}s "
                    f"pat={analysis_subphase_seconds['patterns'] / exported_stocks:.3f}s)",
                    flush=True,
                )
                # Fail as soon as a wide analysis regression is already over
                # the final tolerance instead of serializing the remaining market.
                validate_static_analysis_coverage(exporter, len(stock_ids))

        taiwan_loop_seconds = time.perf_counter() - stock_loop_started

        # Export the taxonomy authority rather than the cache-derived subset so
        # a missing new leader is visible to the completeness and K-line gates.
        global_symbols = all_global_stock_symbols(db)
        cached_global_symbols = set(cached_global_stock_symbols(db, global_symbols))
        for symbol in global_symbols:
            if symbol not in cached_global_symbols:
                for tf, limit in [("D", 360), ("W", 200), ("M", 120)]:
                    exporter.fallback(
                        f"/api/stocks/{symbol}/kline?limit={limit}&tf={tf}",
                        {"stock_id": symbol, "tf": tf, "count": 0, "is_global": True, "bars": []},
                        "configured overseas leader is missing from global_indicator_kline cache",
                    )
                continue
            try:
                source_daily_bars = get_kline_series(db, symbol, limit=2880, tf="D")
                metadata = get_kline_metadata(db, symbol)
                stock_name = get_stock_name(db, symbol)
            except Exception as exc:
                for tf, limit in [("D", 360), ("W", 200), ("M", 120)]:
                    exporter.fallback(
                        f"/api/stocks/{symbol}/kline?limit={limit}&tf={tf}",
                        {"stock_id": symbol, "tf": tf, "count": 0, "is_global": True, "bars": []},
                        f"global stock prefetch failed: {exc}",
                    )
                continue
            for tf, limit in [("D", 360), ("W", 200), ("M", 120)]:
                exporter.safe(
                    f"/api/stocks/{symbol}/kline?limit={limit}&tf={tf}",
                    lambda symbol=symbol, tf=tf, limit=limit, source_daily_bars=source_daily_bars,
                    metadata=metadata, stock_name=stock_name: stock_kline_payload_from_daily(
                        db,
                        symbol,
                        daily_bars=source_daily_bars,
                        limit=limit,
                        tf=tf,
                        metadata=metadata,
                        name=stock_name,
                        theme=None,
                        valuation_tier=None,
                    ),
                    fallback={"stock_id": symbol, "tf": tf, "count": 0, "is_global": True, "bars": []},
                )

        enforce_global_coverage = len(market_stock_ids) >= 100 or int(min_stock_count) > 0
        global_cache_quality = validate_global_stock_cache_coverage(
            global_symbols,
            sorted(cached_global_symbols),
            enforce=enforce_global_coverage,
        )
        required_asset_quality = validate_required_stock_assets(exporter, required_stock_ids)
        analysis_quality = validate_static_analysis_coverage(exporter, exported_stocks)
        kline_quality = validate_static_kline_coverage(
            exporter,
            exported_stocks,
            global_symbols,
            enforce_global=enforce_global_coverage,
        )
        completeness_quality = validate_static_asset_completeness(
            exporter,
            market_stock_ids,
            global_symbols,
        )
        strategy_quality = validate_strategy_lab_payload(
            strategy_lab,
            len(market_stock_ids),
            market_stock_ids,
        )
        elapsed_total = time.perf_counter() - export_started
        print(
            f"[static-export] complete urls={len(exporter.urls)} stocks={exported_stocks} "
            f"taiwan_stock_loop={taiwan_loop_seconds:.1f}s "
            f"subphases=(branches={analysis_subphase_seconds['key_branches']:.1f}s "
            f"val={analysis_subphase_seconds['valuation']:.1f}s "
            f"chip={analysis_subphase_seconds['chip']:.1f}s "
            f"pat={analysis_subphase_seconds['patterns']:.1f}s "
            f"inst={analysis_subphase_seconds['institutional']:.1f}s "
            f"other={analysis_subphase_seconds['other']:.1f}s) "
            f"total={elapsed_total:.1f}s",
            flush=True,
        )

        exporter.finish(
            {
                "mode": "static",
                "health": health,
                "ai": ai,
                "as_of": str(as_of),
                "refresh_mode": refresh_mode,
                "refresh_result": refresh_result,
                "production_freshness": freshness,
                "exported_stock_count": exported_stocks,
                "exported_global_stock_count": len(global_symbols),
                "static_chart_files_per_stock": 4,
                "static_chart_files_per_global_stock": 3,
                "static_export_stock_workers": normalized_stock_workers,
                "static_export_stock_phase_seconds": {
                    key: round(value, 3) for key, value in phase_seconds.items()
                },
                "static_export_analysis_subphase_seconds": {
                    key: round(value, 3) for key, value in analysis_subphase_seconds.items()
                },
                "static_export_total_seconds": round(elapsed_total, 3),
                **universe_quality,
                **global_cache_quality,
                **required_asset_quality,
                **analysis_quality,
                **kline_quality,
                **completeness_quality,
                **strategy_quality,
            }
        )
        _emit_checkpoint("success")
        return {
            "out_dir": str(out_dir),
            "urls": len(exporter.urls),
            "stocks": exported_stocks,
            "global_stocks": len(global_symbols),
            "as_of": str(as_of),
        }
    except Exception as exc:
        if checkpoint_report is not None and not checkpoint_emitted:
            _emit_checkpoint("failed", str(exc))
        raise
    finally:
        db.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Export static JSON files for the Vite frontend.")
    parser.add_argument("--out", default=str(PROJECT_ROOT / "frontend" / "public" / "static-api"))
    parser.add_argument("--refresh-mode", default="daily", choices=["none", "warm", "daily", "bootstrap", "full"])
    parser.add_argument("--skip-refresh", action="store_true")
    parser.add_argument("--min-stock-count", type=int, default=0)
    parser.add_argument("--required-stock-id", action="append", default=[])
    parser.add_argument("--require-production-freshness", action="store_true")
    parser.add_argument(
        "--stock-workers",
        type=int,
        default=1,
        help="per-stock export workers (1-8, production default: 1)",
    )
    parser.add_argument(
        "--checkpoint-report",
        type=Path,
        default=None,
        help="Optional JSON path to record validated SQLite checkpoint readiness.",
    )
    args = parser.parse_args()

    result = export_static_api(
        Path(args.out),
        args.refresh_mode,
        args.skip_refresh,
        min_stock_count=max(0, args.min_stock_count),
        required_stock_ids=list(args.required_stock_id or []),
        require_production_freshness=bool(args.require_production_freshness),
        stock_workers=max(1, min(int(args.stock_workers), 8)),
        checkpoint_report=args.checkpoint_report,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
