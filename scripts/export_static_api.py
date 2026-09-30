#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import math
import shutil
import sys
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
    next_day_pressure_stocks,
    swing_main_stocks,
)
from backend.services.data_status import database_status, stock_data_coverage
from backend.services.etf_holdings_loader import (
    daily_etf_changes,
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
from backend.services.strategy_lab import (
    get_strategy_lab_snapshot,
    right_side_canonical_fingerprint,
    right_side_execution_contract_valid,
)
from backend.services.stock_analysis import stock_analysis_payload
from backend.services.supply_chain_intelligence import prepare_supply_chain_export_cache
from backend.services.industry_taxonomy import listed_global_leader_symbols, stock_search_index, supply_chain_map_payload
from backend.services.sql_compat import FOUR_DIGIT_STOCK_SQL
from backend.services.valuation_engine import list_valuations, valuation_detail_index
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
    if isinstance(current_run, dict) and int(current_run.get("stocks_requested") or 0) > 0:
        return current_run

    if (
        refresh_mode == "daily"
        and isinstance(current_run, dict)
        and bool(current_run.get("reused_verified_snapshot"))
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
                and bool(value.get("ok"))
                and isinstance(value.get("market"), dict)
                and bool(value["market"].get("ok"))
                and isinstance(value.get("mainforce"), dict)
                and bool(value["mainforce"].get("ok"))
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
    tracked = int(etf.get("tracked_etf_count") or 0) if isinstance(etf, dict) else 0
    covered = int(dividend.get("covered_etfs") or 0) if isinstance(dividend, dict) else 0
    if (
        isinstance(etf, dict)
        and etf.get("status") == "success"
        and isinstance(price, dict)
        and bool(price.get("coverage_ok"))
        and isinstance(dividend, dict)
        and dividend.get("status") == "success"
        and tracked > 0
        and covered == tracked
    ):
        return etf
    errors = list(etf.get("errors") or []) if isinstance(etf, dict) else []
    detail = "; ".join(str(value) for value in errors) or "missing current ETF refresh evidence"
    raise RuntimeError("production ETF freshness/coverage gate failed: " + detail)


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

    refresh_result = run_refresh_pipeline(
        db,
        mode=refresh_mode,
        progress_cb=progress_cb,
        mainforce_reuse_preflight=preflight,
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


def api_slug_strict(url: str) -> str:
    # Keep this in sync with frontend/src/stores/apiCache.js staticApiSlug().
    raw = str(url)
    if raw.startswith("http://") or raw.startswith("https://"):
        raw = "/" + raw.split("/", 3)[-1]
    raw = raw.lstrip("/")
    out = []
    for ch in raw:
        if ch.isalnum() or ch in "._-":
            out.append(ch)
        else:
            out.append("_")
    slug = "".join(out).strip("_")
    while "__" in slug:
        slug = slug.replace("__", "_")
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
    path.write_text(
        json.dumps(sanitize(payload), ensure_ascii=False, separators=(",", ":"), sort_keys=True),
        encoding="utf-8",
    )


class StaticApiExporter:
    def __init__(self, out_dir: Path):
        self.out_dir = out_dir
        self.urls: list[dict[str, Any]] = []

    def record(self, url: str, payload: Any, *, source: str = "computed") -> Any:
        file_name = f"{api_slug_strict(url)}.json"
        write_json(self.out_dir / file_name, payload)
        entry = {"url": url, "file": file_name, "source": source}
        if "/kline?" in url and isinstance(payload, dict):
            if int(payload.get("count") or 0) <= 0 or not list(payload.get("bars") or []):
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
        items = list(performance.get("items") or []) if isinstance(performance, dict) else []
        tracked = int(dividend.get("tracked_etf_count") or 0) if isinstance(dividend, dict) else 0
        if (
            not isinstance(toolkit_entry, dict)
            or toolkit_entry.get("source") == "fallback"
            or not isinstance(freshness, dict)
            or not bool(freshness.get("ok"))
            or not items
            or tracked <= 0
            or len(items) != tracked
            or not isinstance(dividend, dict)
            or dividend.get("status") != "ready"
            or int(dividend.get("covered_etf_count") or 0) != tracked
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
                f"price_current={bool((freshness or {}).get('ok')) if isinstance(freshness, dict) else False}, "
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
    return latest_kline_date(db) or date.today()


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


STATIC_TAIWAN_CHART_ANCHORS = ("0050", "0052", "0056")


def available_static_chart_anchor_ids(db) -> list[str]:
    """Return stable Taiwan chart anchors that have usable cached K-lines.

    These ETF routes used to be exported only when a mutable ranking happened
    to mention them.  That made a later full export silently delete an existing
    chart even though its complete K-line history was still in SQLite.
    """

    rows = db.execute(
        text(
            """
            SELECT stock_id
            FROM kline_technical
            WHERE stock_id IN :stock_ids
              AND close > 0
            GROUP BY stock_id
            HAVING COUNT(*) > 0
            """
        ).bindparams(bindparam("stock_ids", expanding=True)),
        {"stock_ids": list(STATIC_TAIWAN_CHART_ANCHORS)},
    ).fetchall()
    available = {str(row[0]).strip() for row in rows if row and row[0]}
    return [stock_id for stock_id in STATIC_TAIWAN_CHART_ANCHORS if stock_id in available]


def all_market_stock_ids(db) -> list[str]:
    """Stocks with K-line data, suitable for a static chart route."""
    rows = db.execute(
        text(
            f"""
            SELECT DISTINCT s.stock_id
            FROM stock_basic s
            JOIN kline_technical k ON k.stock_id = s.stock_id
            WHERE {FOUR_DIGIT_STOCK_SQL.replace('stock_id', 's.stock_id')}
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
    expected_as_of: date | str | None = None,
) -> dict[str, Any]:
    """Do not publish a large market with a missing or empty validation snapshot."""
    if stock_count < 100:
        return {"strategy_lab_status": str((payload or {}).get("status") or "small_dataset")}
    status = str((payload or {}).get("status") or "")
    variants = list((payload or {}).get("variants") or [])
    ready_variant_items = [
        item
        for item in variants
        if int(((item.get("metrics") or {}).get("sample_count") or 0)) >= 30
    ]
    ready_variants = len(ready_variant_items)
    families = list((payload or {}).get("families") or [])
    ready_family_ids = {
        str(item.get("family"))
        for item in families
        if item.get("family")
        and int(((item.get("metrics") or {}).get("sample_count") or 0)) >= 30
    }
    family_ids = {str(item.get("family") or "") for item in families if item.get("family")}
    missing_families = sorted(EXPECTED_STRATEGY_FAMILIES - family_ids)
    extra_families = sorted(family_ids - EXPECTED_STRATEGY_FAMILIES)
    duplicate_families = len(families) != len(family_ids)
    decisions = list((payload or {}).get("stock_decisions") or [])
    expected_ids = {
        str(stock_id).strip().upper()
        for stock_id in (expected_stock_ids or [])
        if str(stock_id).strip()
    }
    decisions_by_stock: dict[str, dict[str, Any]] = {}
    for item in decisions:
        stock_id = str(item.get("stock_id") or "").strip().upper()
        if stock_id and (not expected_ids or stock_id in expected_ids):
            decisions_by_stock[stock_id] = item
    decision_count = (
        len(decisions_by_stock)
        if decisions
        else int((payload or {}).get("decision_count") or 0)
    )
    allowed_decision_gaps = max(5, math.ceil(stock_count * 0.01))
    minimum_decisions = max(0, stock_count - allowed_decision_gaps)
    valid_market_views = 0
    quarantined_decisions = 0
    unsafe_quarantined: list[str] = []
    for item in decisions_by_stock.values():
        view = item.get("market_view") or {}
        score = view.get("score")
        coverage = view.get("coverage_ratio")
        try:
            score_valid = math.isfinite(float(score)) and -100 <= float(score) <= 100
            coverage_valid = math.isfinite(float(coverage)) and 0 <= float(coverage) <= 1
        except (TypeError, ValueError):
            score_valid = coverage_valid = False
        if view.get("stance") in {"bullish", "bearish"} and score_valid and coverage_valid:
            valid_market_views += 1
        if view.get("quality_status") == "quarantined":
            quarantined_decisions += 1
            entry = item.get("entry") or {}
            exit_plan = item.get("exit") or {}
            quality = item.get("research_quality") or view.get("quality") or {}
            if (
                item.get("decision") != "wait_for_signal"
                or item.get("is_active_signal") is not False
                or list(entry.get("range") or [])
                or exit_plan.get("stop") is not None
                or list(exit_plan.get("targets") or [])
                or view.get("confidence") != "low"
                or quality.get("status") != "quarantined"
            ):
                unsafe_quarantined.append(str(item.get("stock_id") or "unknown"))
    invalid_market_views = max(decision_count - valid_market_views, 0)
    right_side_items = list((payload or {}).get("right_side_candidates") or [])
    right_side_summary = dict((payload or {}).get("right_side_summary") or {})
    right_side_invalid: list[str] = []
    right_side_ids: set[str] = set()
    right_side_actionable = 0
    right_side_conditional = 0
    right_side_experimental_pilot = 0
    right_side_status_counts: dict[str, int] = {}
    payload_as_of = str((payload or {}).get("as_of") or "").strip()
    expected_payload_as_of = str(expected_as_of or payload_as_of).strip()
    payload_regime = str(((payload or {}).get("regime") or {}).get("regime") or "")
    variants_by_id = {
        str(item.get("id") or ""): item
        for item in variants
        if isinstance(item, dict) and item.get("id")
    }
    current_signals = list((payload or {}).get("current_signals") or [])
    variant_gates = dict(
        ((payload or {}).get("evidence_policy") or {}).get("right_side_variant_gates") or {}
    )
    allowed_right_side_statuses = {
        "actionable",
        "conditional",
        "experimental_pilot",
        "watch",
        "blocked_chip_confirmation",
        "blocked_exit_data",
        "blocked_exit_alert",
    }
    for item in right_side_items:
        stock_id = str(item.get("stock_id") or "").strip().upper()
        plan = item.get("right_side") or {}
        plan_status = str(plan.get("status") or "")
        if not stock_id or stock_id in right_side_ids:
            right_side_invalid.append(stock_id or "missing_stock_id")
            continue
        right_side_ids.add(stock_id)
        right_side_status_counts[plan_status] = right_side_status_counts.get(plan_status, 0) + 1
        candidate_exact_date = bool(
            payload_as_of
            and payload_as_of == expected_payload_as_of
            and str(item.get("as_of") or "").strip() == payload_as_of
            and str(item.get("signal_date") or "").strip() == payload_as_of
        )
        if not candidate_exact_date:
            right_side_invalid.append(stock_id)
        if plan_status not in allowed_right_side_statuses:
            right_side_invalid.append(stock_id)
            continue
        if plan_status in {"actionable", "conditional", "experimental_pilot"}:
            entry = item.get("entry") or {}
            exit_plan = item.get("exit") or {}
            exit_alert = item.get("exit_alert") or {}
            entry_range = list(entry.get("range") or [])
            chip_status = str((item.get("chip_confirmation") or {}).get("status") or "")
            evidence_gate = item.get("evidence_gate") or {}
            strategy_id = str(item.get("strategy_id") or "")
            variant_payload = variants_by_id.get(strategy_id)
            criteria = {
                str(criterion.get("id") or ""): str(criterion.get("state") or "")
                for criterion in (plan.get("criteria") or [])
                if isinstance(criterion, dict)
            }
            required_criteria = {
                "fixed_rule_temporal_validation",
                "current_regime_evidence",
                "market_view",
                "trend_alignment",
                "relative_strength",
                "breakout_location",
                "orderly_volume",
                "controlled_day_move",
            }
            criteria_valid = set(criteria) == required_criteria and all(
                state
                == (
                    "fail"
                    if plan_status == "experimental_pilot"
                    and criterion_id == "current_regime_evidence"
                    else "pass"
                )
                for criterion_id, state in criteria.items()
            )
            try:
                trigger_price = float(plan.get("trigger_price"))
                chase_cap = float(plan.get("chase_cap"))
                plan_stop = float(plan.get("stop"))
                exit_stop = float(exit_plan.get("stop"))
                effective_multiplier = float(plan.get("effective_position_multiplier"))
                effective_max_position = float(plan.get("effective_max_position_pct"))
                suggested_initial_position = float(plan.get("suggested_initial_position_pct"))
                base_max_position = float(plan.get("max_position_pct"))
                market_multiplier = float(plan.get("market_regime_multiplier"))
                chip_multiplier = float(plan.get("chip_position_multiplier"))
                starter_pct = float(plan.get("starter_pct_of_planned_position"))
                entry_valid_bars = int(entry.get("valid_bars") or 0)
                fixed_sample_count = float(evidence_gate.get("sample_count"))
                fixed_avg_return = float(evidence_gate.get("avg_return_pct"))
                fixed_profit_factor = float(evidence_gate.get("profit_factor"))
                regime_evidence = plan.get("regime_evidence") or {}
                item_regime = str(item.get("regime") or "")
                evidence_regime = str(regime_evidence.get("regime") or "")
                current_regime_sample_count = float(regime_evidence.get("sample_count"))
                current_regime_avg_return = float(regime_evidence.get("avg_return_pct"))
                current_regime_profit_factor = float(regime_evidence.get("profit_factor"))
                prices_valid = (
                    len(entry_range) == 2
                    and all(math.isfinite(float(value)) and float(value) > 0 for value in entry_range)
                    and all(
                        math.isfinite(value)
                        for value in (trigger_price, chase_cap, plan_stop, exit_stop)
                    )
                    and 0.0 < plan_stop < trigger_price <= chase_cap
                    and math.isclose(float(entry_range[0]), trigger_price, rel_tol=0.0, abs_tol=0.011)
                    and math.isclose(float(entry_range[1]), chase_cap, rel_tol=0.0, abs_tol=0.011)
                    and math.isclose(exit_stop, plan_stop, rel_tol=0.0, abs_tol=0.011)
                )
                position_valid = (
                    all(
                        math.isfinite(value)
                        for value in (
                            effective_multiplier,
                            effective_max_position,
                            suggested_initial_position,
                            base_max_position,
                            market_multiplier,
                            chip_multiplier,
                            starter_pct,
                        )
                    )
                    and 0.0 < effective_multiplier <= 1.0
                    and 0.0 < suggested_initial_position <= effective_max_position <= base_max_position <= 5.0
                    and 0.0 < market_multiplier <= 1.0
                    and 0.0 < chip_multiplier <= 1.0
                    and 0.0 < starter_pct <= 100.0
                    and math.isclose(
                        effective_multiplier,
                        market_multiplier * chip_multiplier,
                        rel_tol=0.0,
                        abs_tol=0.0015,
                    )
                    and math.isclose(
                        effective_max_position,
                        base_max_position * effective_multiplier,
                        rel_tol=0.0,
                        abs_tol=0.0015,
                    )
                    and math.isclose(
                        suggested_initial_position,
                        effective_max_position * starter_pct / 100.0,
                        rel_tol=0.0,
                        abs_tol=0.0015,
                    )
                )
                fixed_evidence_valid = bool(
                    all(
                        math.isfinite(value)
                        for value in (
                            fixed_sample_count,
                            fixed_avg_return,
                            fixed_profit_factor,
                        )
                    )
                    and fixed_sample_count >= 30
                    and fixed_avg_return > 0.0
                    and fixed_profit_factor > 1.0
                )
                normal_regime_evidence_valid = bool(
                    payload_regime
                    and item_regime == payload_regime
                    and evidence_regime == payload_regime
                    and all(
                        math.isfinite(value)
                        for value in (
                            current_regime_sample_count,
                            current_regime_avg_return,
                            current_regime_profit_factor,
                        )
                    )
                    and current_regime_sample_count >= 100
                    and current_regime_avg_return > 0.0
                    and current_regime_profit_factor > 1.0
                )
                pilot_safety_valid = True
                if plan_status == "experimental_pilot":
                    pilot_safety = plan.get("pilot_safety") or {}
                    recent_12m = pilot_safety.get("recent_12m") or {}
                    recent_sample_count = float(recent_12m.get("sample_count"))
                    recent_avg_return = float(recent_12m.get("avg_return_pct"))
                    recent_profit_factor = float(recent_12m.get("profit_factor"))
                    declared_regime_avg_floor = float(
                        pilot_safety.get("regime_avg_return_floor_exclusive_pct")
                    )
                    declared_regime_pf_floor = float(
                        pilot_safety.get("regime_profit_factor_floor_inclusive")
                    )
                    declared_recent_minimum = float(
                        pilot_safety.get("recent_minimum_sample_count")
                    )
                    pilot_safety_valid = (
                        payload_regime.startswith("bear_")
                        and item_regime == payload_regime
                        and evidence_regime == payload_regime
                        and all(
                            math.isfinite(value)
                            for value in (
                                current_regime_sample_count,
                                current_regime_avg_return,
                                current_regime_profit_factor,
                                recent_sample_count,
                                recent_avg_return,
                                recent_profit_factor,
                                declared_regime_avg_floor,
                                declared_regime_pf_floor,
                                declared_recent_minimum,
                            )
                        )
                        and current_regime_sample_count >= 100
                        and current_regime_avg_return > -0.5
                        and current_regime_profit_factor >= 0.9
                        and recent_sample_count >= 100
                        and recent_avg_return > 0.0
                        and recent_profit_factor > 1.0
                        and declared_regime_avg_floor == -0.5
                        and declared_regime_pf_floor == 0.9
                        and declared_recent_minimum == 100
                        and pilot_safety.get("regime_not_catastrophic") is True
                        and pilot_safety.get("recent_12m_pass") is True
                    )
            except (TypeError, ValueError):
                prices_valid = False
                position_valid = False
                fixed_evidence_valid = False
                normal_regime_evidence_valid = False
                pilot_safety_valid = False
                entry_valid_bars = 0
                effective_max_position = float("inf")
                suggested_initial_position = float("inf")
            if (
                item.get("decision") != "buy_on_confirmation"
                or item.get("chase") != "chase_allowed"
                or item.get("execution_lane") != "right_side"
                or evidence_gate.get("actionable") is not True
                or evidence_gate.get("scope") != "fixed_rule_temporal_validation"
                or evidence_gate.get("evidence_class")
                != "retrospective_temporal_validation_not_untouched_prospective_oos"
                or not fixed_evidence_valid
                or criteria.get("fixed_rule_temporal_validation") != "pass"
                or not criteria_valid
                or (
                    plan_status in {"actionable", "conditional"}
                    and not normal_regime_evidence_valid
                )
                or (
                    plan_status == "experimental_pilot"
                    and (
                        plan.get("risk_class") != "counter_regime_experimental"
                        or not pilot_safety_valid
                        or effective_max_position > 0.5
                        or suggested_initial_position > 0.25
                    )
                )
                or plan.get("entry_policy") != "next_session_stop_limit"
                or entry_valid_bars != 1
                or bool(exit_alert.get("triggered"))
                or exit_alert.get("status") != "available"
                or not prices_valid
                or not position_valid
                or (plan_status == "actionable" and chip_status != "pass")
                or (plan_status == "conditional" and chip_status != "conditional_pass")
                or (plan_status == "experimental_pilot" and chip_status != "pass")
                or variant_payload is None
                or not right_side_execution_contract_valid(
                    item,
                    expected_as_of=expected_payload_as_of,
                    variant_payload=variant_payload,
                )
                or variant_gates.get(strategy_id) != evidence_gate
            ):
                right_side_invalid.append(stock_id)

            qualified_items: list[dict[str, Any]] = []
            for signal in current_signals:
                if (
                    str(signal.get("stock_id") or "").strip().upper() != stock_id
                    or str((signal.get("right_side") or {}).get("status") or "") != plan_status
                ):
                    continue
                signal_variant = variants_by_id.get(str(signal.get("strategy_id") or ""))
                if signal_variant is not None and right_side_execution_contract_valid(
                    signal,
                    expected_as_of=expected_payload_as_of,
                    variant_payload=signal_variant,
                ):
                    qualified_items.append(signal)
            matching_source = next(
                (
                    signal
                    for signal in qualified_items
                    if str(signal.get("strategy_id") or "") == strategy_id
                    and right_side_canonical_fingerprint(signal)
                    == right_side_canonical_fingerprint(item)
                ),
                None,
            )
            qualified_strategies = sorted(
                {
                    str(signal.get("strategy_id") or "")
                    for signal in qualified_items
                    if signal.get("strategy_id")
                }
            )
            qualified_families = sorted(
                {
                    str(signal.get("family") or "")
                    for signal in qualified_items
                    if signal.get("family")
                }
            )
            try:
                confluence_valid = (
                    int(item.get("qualified_count")) == len(qualified_strategies)
                    and int(item.get("confluence_count")) == len(qualified_strategies)
                    and sorted(str(value) for value in (item.get("confluence_strategies") or []))
                    == qualified_strategies
                    and sorted(str(value) for value in (item.get("confluence_families") or []))
                    == qualified_families
                    and strategy_id in qualified_strategies
                    and matching_source is not None
                )
            except (TypeError, ValueError):
                confluence_valid = False
            if not confluence_valid:
                right_side_invalid.append(stock_id)
            if plan_status == "actionable":
                right_side_actionable += 1
            elif plan_status == "conditional":
                right_side_conditional += 1
            else:
                right_side_experimental_pilot += 1
        else:
            entry = item.get("entry") or {}
            exit_plan = item.get("exit") or {}
            exit_alert = item.get("exit_alert") or {}
            try:
                valid_bars = int(entry.get("valid_bars") or 0)
            except (TypeError, ValueError):
                valid_bars = -1
            non_executable = bool(
                item.get("decision") != "buy_on_confirmation"
                and item.get("chase") == "do_not_chase"
                and not list(entry.get("range") or [])
                and valid_bars == 0
                and exit_plan.get("stop") is None
                and not list(exit_plan.get("targets") or [])
            )
            exit_data_contract = bool(
                plan_status != "blocked_exit_data"
                or (
                    exit_alert.get("status") == "insufficient"
                    and "material_exit_inputs_incomplete"
                    in list(exit_alert.get("reason_codes") or [])
                )
            )
            exit_alert_contract = bool(
                plan_status != "blocked_exit_alert"
                or (
                    exit_alert.get("triggered") is True
                    and item.get("decision") == "avoid_or_reduce"
                )
            )
            if not non_executable or not exit_data_contract or not exit_alert_contract:
                right_side_invalid.append(stock_id)
    if str((payload or {}).get("model_version") or "").endswith(("-v8", "-v9")):
        declared_status_counts = dict(right_side_summary.get("status_counts") or {})
        try:
            normalized_declared_status_counts = {
                str(key): int(value or 0)
                for key, value in declared_status_counts.items()
                if int(value or 0) > 0
            }
            summary_counts_valid = (
                int(right_side_summary.get("candidate_count") or 0) == len(right_side_items)
                and int(right_side_summary.get("actionable_count") or 0) == right_side_actionable
                and int(right_side_summary.get("conditional_count") or 0) == right_side_conditional
                and int(right_side_summary.get("experimental_pilot_count") or 0)
                == right_side_experimental_pilot
            )
        except (TypeError, ValueError):
            normalized_declared_status_counts = {}
            summary_counts_valid = False
        if (
            not right_side_summary
            or not summary_counts_valid
            or normalized_declared_status_counts
            != {key: value for key, value in right_side_status_counts.items() if value > 0}
        ):
            right_side_invalid.append("summary_mismatch")
    evidence_policy = dict((payload or {}).get("evidence_policy") or {})
    actionable_long_family_count = int(
        evidence_policy.get("actionable_long_family_count") or 0
    )
    if (
        status != "ready"
        or ready_variants < 4
        or len(ready_family_ids) < 4
        or actionable_long_family_count < 1
        or missing_families
        or extra_families
        or duplicate_families
        or decision_count < minimum_decisions
        or invalid_market_views > allowed_decision_gaps
        or unsafe_quarantined
        or right_side_invalid
    ):
        raise RuntimeError(
            "strategy lab coverage failed: "
            f"status={status or 'missing'}, ready_variants={ready_variants}, ready_families={len(ready_family_ids)}, "
            f"actionable_long_families={actionable_long_family_count}, "
            f"missing_families={missing_families}, extra_families={extra_families}, "
            f"duplicate_families={duplicate_families}, decisions={decision_count}/{stock_count} "
            f"(minimum {minimum_decisions}), valid_market_views={valid_market_views}/{decision_count}, "
            f"unsafe_quarantined={unsafe_quarantined[:5]}"
            f", invalid_right_side={right_side_invalid[:5]}"
        )
    result = {
        "strategy_lab_status": status,
        "strategy_lab_ready_variants": ready_variants,
        "strategy_lab_family_count": len(ready_family_ids),
        "strategy_lab_family_ids": sorted(family_ids),
        "strategy_lab_current_count": int((payload or {}).get("current_count") or 0),
        "strategy_lab_actionable_long_family_count": actionable_long_family_count,
        "strategy_lab_decision_count": decision_count,
        "strategy_lab_market_view_count": valid_market_views,
        "strategy_lab_quarantined_decision_count": quarantined_decisions,
    }
    if right_side_summary or str((payload or {}).get("model_version") or "").endswith(("-v8", "-v9")):
        result.update(
            {
                "strategy_lab_right_side_actionable_count": right_side_actionable,
                "strategy_lab_right_side_conditional_count": right_side_conditional,
                "strategy_lab_right_side_experimental_pilot_count": right_side_experimental_pilot,
            }
        )
    return result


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
    return {
        "stock_id": stock_id,
        "name": name,
        "valuation": {},
        "chip": {},
        "chip_series": {"items": []},
        "patterns": {"patterns": []},
        "key_branches": {"branches": []},
        "institutional": {"institutions": [], "signals": []},
        "chip_conclusion": {},
        "strategy_decision": strategy_decision,
        "etf": {"stock_id": stock_id, "holder_count": 0, "items": []},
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
) -> dict[str, Any]:
    """Compute one stock's four static payloads in an isolated read session."""

    worker_started = time.perf_counter()
    owns_session = db_session is None
    db = db_session or SessionLocal()
    result: dict[str, Any] = {
        "stock_id": stock_id,
        "klines": [],
        "analysis": None,
        "prefetch_error": None,
        "timings": {},
    }
    try:
        analysis_fallback = stock_analysis_fallback_payload(
            db,
            stock_id,
            {stock_id: strategy_decision} if strategy_decision else {},
            {stock_id: entry_signal} if entry_signal else {},
        )
        result["analysis_fallback"] = analysis_fallback
        prefetch_started = time.perf_counter()
        try:
            source_daily_bars = get_kline_series(db, stock_id, limit=2880, tf="D")
            metadata = get_kline_metadata(db, stock_id)
            stock_name = get_stock_name(db, stock_id)
            stock_theme = stock_theme_or_none(db, stock_id)
            val_row = db.execute(
                text("SELECT tier FROM valuation_snapshot WHERE stock_id=:sid"),
                {"sid": stock_id},
            ).fetchone()
            valuation_tier = str(val_row[0]) if val_row and val_row[0] else None
        except Exception as exc:
            result["prefetch_error"] = str(exc)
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
        try:
            integrated_decision = integrate_strategy_decision(strategy_decision, entry_signal)
            result["analysis"] = stock_analysis_payload(
                db,
                stock_id,
                strategy_decision=integrated_decision,
                bars=source_daily_bars[-360:],
                supply_chain_export_cache=supply_chain_export_cache,
            )
        except Exception as exc:
            result["analysis_error"] = str(exc)
        result["timings"]["analysis"] = time.perf_counter() - analysis_started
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

    try:
        refresh_result, production_preflight = _run_refresh_with_production_preflight(
            db,
            refresh_mode=refresh_mode,
            skip_refresh=skip_refresh,
            require_production_freshness=require_production_freshness,
            progress_cb=lambda msg, pct: print(f"{pct:3d}% {msg}"),
        )

        freshness: dict[str, Any] | None = None
        if require_production_freshness:
            require_current_etf_toolkit_run(
                refresh_result,
                refresh_mode=refresh_mode,
                skip_refresh=skip_refresh,
            )
            freshness = production_freshness_report(db)
            current_mainforce_run = require_current_mainforce_run(
                refresh_result,
                refresh_mode=refresh_mode,
                skip_refresh=skip_refresh,
                final_freshness=freshness,
            )
            # The 16:20 writer already gates its own current HTTP run. The final
            # deploy treats the persisted same-day snapshot as authority so a
            # transient 17:10 third-party retry failure cannot reject an already
            # verified current cache.
            freshness["current_mainforce_run_observed"] = (
                {
                    key: current_mainforce_run.get(key)
                    for key in (
                        "status",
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
                raise RuntimeError(
                    "production freshness gate failed: " + "; ".join(freshness["errors"])
                )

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
        chart_anchor_ids = available_static_chart_anchor_ids(db)
        universe_quality = validate_market_stock_universe(
            market_stock_ids,
            minimum=max(0, int(min_stock_count)),
            required_stock_ids=required_stock_ids,
        )
        stable_chart_stock_ids = list(dict.fromkeys([*market_stock_ids, *chart_anchor_ids]))
        stock_ids = list(dict.fromkeys([*stable_chart_stock_ids, *priority_stock_ids]))
        exported_stocks = 0
        normalized_stock_workers = max(1, min(int(stock_workers), 8))
        supply_chain_export_cache = prepare_supply_chain_export_cache(db)
        # Publish schema preparation and the strategy snapshot before worker
        # sessions enter the read-only hot path.
        db.commit()
        phase_seconds = {"prefetch": 0.0, "klines": 0.0, "analysis": 0.0, "total": 0.0}

        def produce_stock_bundle(sid: str) -> dict[str, Any]:
            return build_taiwan_stock_export_bundle(
                sid,
                strategy_decisions.get(sid),
                entry_signal_map.get(sid),
                supply_chain_export_cache,
                db_session=db if normalized_stock_workers == 1 else None,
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
                    f"analysis_cpu={phase_seconds['analysis'] / exported_stocks:.3f}s/stock",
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
        required_asset_quality = validate_required_stock_assets(
            exporter,
            list(dict.fromkeys([*(required_stock_ids or []), *chart_anchor_ids])),
        )
        analysis_quality = validate_static_analysis_coverage(exporter, exported_stocks)
        kline_quality = validate_static_kline_coverage(
            exporter,
            exported_stocks,
            global_symbols,
            enforce_global=enforce_global_coverage,
        )
        completeness_quality = validate_static_asset_completeness(
            exporter,
            stable_chart_stock_ids,
            global_symbols,
        )
        strategy_quality = validate_strategy_lab_payload(
            strategy_lab,
            len(market_stock_ids),
            market_stock_ids,
            as_of,
        )
        elapsed_total = time.perf_counter() - export_started
        print(
            f"[static-export] complete urls={len(exporter.urls)} stocks={exported_stocks} "
            f"taiwan_stock_loop={taiwan_loop_seconds:.1f}s total={elapsed_total:.1f}s",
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
                "static_taiwan_chart_stock_count": len(stable_chart_stock_ids),
                "static_taiwan_chart_anchor_ids": chart_anchor_ids,
                "static_export_stock_workers": normalized_stock_workers,
                "static_export_stock_phase_seconds": {
                    key: round(value, 3) for key, value in phase_seconds.items()
                },
                **universe_quality,
                **global_cache_quality,
                **required_asset_quality,
                **analysis_quality,
                **kline_quality,
                **completeness_quality,
                **strategy_quality,
            }
        )
        return {
            "out_dir": str(out_dir),
            "urls": len(exporter.urls),
            "stocks": exported_stocks,
            "global_stocks": len(global_symbols),
            "as_of": str(as_of),
        }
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
    args = parser.parse_args()

    result = export_static_api(
        Path(args.out),
        args.refresh_mode,
        args.skip_refresh,
        min_stock_count=max(0, args.min_stock_count),
        required_stock_ids=list(args.required_stock_id or []),
        require_production_freshness=bool(args.require_production_freshness),
        stock_workers=max(1, min(int(args.stock_workers), 8)),
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
