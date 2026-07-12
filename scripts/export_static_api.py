#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import math
import shutil
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable

from sqlalchemy import text

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.database import SessionLocal, init_database_schema
from backend.services.branch_classifier import (
    key_branch_stocks,
    next_day_pressure_stocks,
    swing_main_stocks,
)
from backend.services.chip_strength import chip_strength_series, chip_strength_summary
from backend.services.data_status import database_status, stock_data_coverage
from backend.services.etf_holdings_loader import (
    daily_etf_changes,
    etf_data_status,
    etf_holdings_diff,
    etf_overview,
    etf_top_holdings_ranking,
    stock_etf_reverse_lookup,
    stock_flow_ranking,
)
from backend.services.kline_read import get_kline_metadata, get_kline_series, get_stock_name
from backend.services.pattern_catalog import get_catalog
from backend.services.pattern_ranker import get_pattern_rank_history_dates, get_pattern_rankings
from backend.services.refresh_pipeline import latest_kline_date, run_refresh_pipeline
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
from backend.services.stock_analysis import stock_analysis_payload
from backend.services.industry_taxonomy import listed_global_leader_symbols, stock_search_index, supply_chain_map_payload
from backend.services.sql_compat import FOUR_DIGIT_STOCK_SQL
from backend.services.valuation_engine import list_valuations, valuation_detail_index
from backend.services.valuation_inputs import valuation_review_queue
from backend.services.watchlist_store import list_watchlist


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
        json.dumps(sanitize(payload), ensure_ascii=False, indent=2, sort_keys=True),
        encoding="utf-8",
    )


class StaticApiExporter:
    def __init__(self, out_dir: Path):
        self.out_dir = out_dir
        self.urls: list[dict[str, Any]] = []

    def record(self, url: str, payload: Any, *, source: str = "computed") -> Any:
        file_name = f"{api_slug_strict(url)}.json"
        write_json(self.out_dir / file_name, payload)
        self.urls.append({"url": url, "file": file_name, "source": source})
        return payload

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
            error = str(exc)[:500]
            payload = sanitize(fallback)
            if isinstance(payload, dict):
                payload["_static_export_error"] = error
            result = self.record(url, payload, source="fallback")
            self.urls[-1]["error"] = error
            return result

    def finish(self, extra: dict[str, Any]) -> None:
        manifest = {
            "generated_at": datetime.utcnow().isoformat(timespec="seconds") + "Z",
            "count": len(self.urls),
            "urls": self.urls,
            **extra,
        }
        write_json(self.out_dir / "_manifest.json", manifest)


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


def all_global_stock_symbols(db) -> list[str]:
    """Overseas listed leaders with stored K-line data; excludes TW duplicates and commodity futures."""
    rows = db.execute(
        text(
            """
            SELECT DISTINCT symbol
            FROM global_indicator_kline
            WHERE UPPER(COALESCE(market, '')) NOT IN ('TW', 'COMEX')
            ORDER BY UPPER(symbol)
            """
        )
    ).fetchall()
    allowed = listed_global_leader_symbols()
    return [str(row[0]).upper() for row in rows if row and row[0] and str(row[0]).lower() in allowed]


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


def validate_strategy_lab_payload(payload: Any, stock_count: int) -> dict[str, Any]:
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
    decision_count = int((payload or {}).get("decision_count") or 0)
    minimum_decisions = math.floor(stock_count * 0.90)
    if (
        status != "ready"
        or ready_variants < 4
        or len(ready_family_ids) < 4
        or decision_count < minimum_decisions
    ):
        raise RuntimeError(
            "strategy lab coverage failed: "
            f"status={status or 'missing'}, ready_variants={ready_variants}, ready_families={len(ready_family_ids)}, "
            f"decisions={decision_count}/{stock_count} (minimum {minimum_decisions})"
        )
    return {
        "strategy_lab_status": status,
        "strategy_lab_ready_variants": ready_variants,
        "strategy_lab_family_count": len(ready_family_ids),
        "strategy_lab_current_count": int((payload or {}).get("current_count") or 0),
        "strategy_lab_decision_count": decision_count,
    }


def export_static_api(out_dir: Path, refresh_mode: str, skip_refresh: bool) -> dict[str, Any]:
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    init_database_schema()
    db = SessionLocal()
    exporter = StaticApiExporter(out_dir)
    refresh_result: dict[str, Any] | None = None

    try:
        if not skip_refresh and refresh_mode != "none":
            refresh_result = run_refresh_pipeline(db, mode=refresh_mode, progress_cb=lambda msg, pct: print(f"{pct:3d}% {msg}"))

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

        exporter.safe("/api/etf/status", lambda: etf_data_status(db), fallback={"needs_load": False, "can_compare": True})
        overview = exporter.safe("/api/etf/overview", lambda: {"items": etf_overview(db)}, fallback={"items": []})
        exporter.safe("/api/etf/overview?only_active=true", lambda: {"items": etf_overview(db, only_active=True)}, fallback={"items": []})
        exporter.safe("/api/etf/overview?only_active=false", lambda: {"items": etf_overview(db, only_active=False)}, fallback={"items": []})
        exporter.safe("/api/etf/flow-ranking?days=1&only_active=true", lambda: stock_flow_ranking(db, days=1, only_active=True), fallback={"buys": [], "sells": []})
        exporter.safe("/api/etf/flow-ranking?days=1&only_active=false", lambda: stock_flow_ranking(db, days=1, only_active=False), fallback={"buys": [], "sells": []})
        exporter.safe("/api/etf/top-holdings", lambda: etf_top_holdings_ranking(db, only_active=True, limit=50), fallback={"items": []})
        exporter.safe("/api/etf/daily-changes?only_active=true", lambda: daily_etf_changes(db, only_active=True, limit=200), fallback={"items": []})
        exporter.safe("/api/etf/daily-changes?only_active=false", lambda: daily_etf_changes(db, only_active=False, limit=200), fallback={"items": []})

        for row in (overview.get("items") or [])[:20]:
            etf_id = str(row.get("etf_id") or row.get("stock_id") or "").strip()
            if etf_id:
                exporter.safe(f"/api/etf/{etf_id}/diff", lambda etf_id=etf_id: etf_holdings_diff(db, etf_id), fallback={"items": []})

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
        stock_ids = list(dict.fromkeys([*all_market_stock_ids(db), *priority_stock_ids]))
        exported_stocks = 0
        for sid in stock_ids:
            last_daily_date: str | None = None
            for tf, limit in [("D", 360), ("W", 200), ("M", 120)]:
                payload = exporter.safe(
                    f"/api/stocks/{sid}/kline?limit={limit}&tf={tf}",
                    lambda sid=sid, tf=tf, limit=limit: stock_kline_payload(db, sid, limit=limit, tf=tf),
                    fallback={"stock_id": sid, "tf": tf, "count": 0, "bars": []},
                )
                if tf == "D" and payload.get("bars"):
                    last_daily_date = str(payload["bars"][-1].get("date") or "")
            exporter.safe(
                f"/api/etf/stock/{sid}",
                lambda sid=sid: stock_etf_reverse_lookup(db, sid),
                fallback={"stock_id": sid, "holder_count": 0, "items": []},
            )
            if last_daily_date:
                exporter.safe(
                    f"/api/chip-strength/{sid}?as_of={last_daily_date}",
                    lambda sid=sid, last_daily_date=last_daily_date: chip_strength_summary(db, sid, datetime.fromisoformat(last_daily_date).date()),
                    fallback={"stock_id": sid, "as_of": last_daily_date},
                )
                exporter.safe(
                    f"/api/chip-strength/{sid}/series?days=20&as_of={last_daily_date}",
                    lambda sid=sid, last_daily_date=last_daily_date: chip_strength_series(db, sid, datetime.fromisoformat(last_daily_date).date(), days=20),
                    fallback={"stock_id": sid, "as_of": last_daily_date, "items": []},
                )
            exporter.safe(
                f"/api/stocks/{sid}/analysis",
                lambda sid=sid: stock_analysis_payload(
                    db,
                    sid,
                    strategy_decision=integrate_strategy_decision(
                        strategy_decisions.get(sid),
                        entry_signal_map.get(sid),
                    ),
                ),
                fallback={
                    "stock_id": sid,
                    "name": get_stock_name(db, sid),
                    "valuation": {},
                    "chip": {},
                    "chip_series": {"items": []},
                    "patterns": {"patterns": []},
                    "key_branches": {"branches": []},
                    "institutional": {"institutions": [], "signals": []},
                    "chip_conclusion": {},
                    "strategy_decision": integrate_strategy_decision(
                        strategy_decisions.get(sid),
                        entry_signal_map.get(sid),
                    ),
                    "etf": {"items": []},
                    "derivatives": {"convertible_bonds": [], "stock_futures": [], "interpretation": {}},
                    "warrants": {"signal": "no_data"},
                    "supply_chain": {
                        "tags": [],
                        "segments": [],
                        "primary_segment": {},
                        "active_segment_id": "",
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
                },
            )
            exported_stocks += 1

        global_symbols = all_global_stock_symbols(db)
        for symbol in global_symbols:
            for tf, limit in [("D", 360), ("W", 200), ("M", 120)]:
                exporter.safe(
                    f"/api/stocks/{symbol}/kline?limit={limit}&tf={tf}",
                    lambda symbol=symbol, tf=tf, limit=limit: stock_kline_payload(db, symbol, limit=limit, tf=tf),
                    fallback={"stock_id": symbol, "tf": tf, "count": 0, "is_global": True, "bars": []},
                )

        analysis_quality = validate_static_analysis_coverage(exporter, exported_stocks)
        strategy_quality = validate_strategy_lab_payload(strategy_lab, exported_stocks)

        exporter.finish(
            {
                "mode": "static",
                "health": health,
                "ai": ai,
                "as_of": str(as_of),
                "refresh_mode": refresh_mode,
                "refresh_result": refresh_result,
                "exported_stock_count": exported_stocks,
                "exported_global_stock_count": len(global_symbols),
                "static_chart_files_per_stock": 7,
                "static_chart_files_per_global_stock": 3,
                **analysis_quality,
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
    args = parser.parse_args()

    result = export_static_api(Path(args.out), args.refresh_mode, args.skip_refresh)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
