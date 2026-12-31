#!/usr/bin/env python3
"""Patch a validated Pages snapshot without rebuilding the full static site.

The market-close path updates only Taiwan D/W/M K-line JSON.  The ETF path
updates ETF market/diff files and only the ETF section of existing stock
analysis assets. Non-ETF analysis fields keep their original data dates.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.database import SessionLocal, init_database_schema
from backend.services.kline_read import get_kline_series
from backend.services.etf_holdings_loader import stock_etf_exposure
from backend.services.scheduled_refresh import (
    resolve_scheduled_target,
    scheduled_data_snapshot,
    validate_market_close_snapshot,
)
from scripts.export_static_api import (
    StaticApiExporter,
    all_market_stock_ids,
    api_slug_strict,
    empty_etf_exposure,
    export_etf_static_assets,
    preload_etf_exposure_by_stock,
    stock_kline_payload_from_daily,
    validate_market_stock_universe,
    write_json,
)

_DEFAULT_STOCK_ETF_EXPOSURE = stock_etf_exposure


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _read_json(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise RuntimeError(f"expected JSON object at {path}")
    return payload


def load_base_manifest(static_dir: Path, *, min_stock_count: int) -> dict[str, Any]:
    manifest_path = static_dir / "_manifest.json"
    if not manifest_path.exists():
        raise RuntimeError("incremental export requires a cached full-site _manifest.json")
    manifest = _read_json(manifest_path)
    exported = int(manifest.get("exported_stock_count") or 0)
    if exported < min_stock_count:
        raise RuntimeError(f"cached full-site universe {exported} < {min_stock_count}")
    if int(manifest.get("required_stock_asset_count") or 0) < 4:
        raise RuntimeError("cached full-site snapshot is missing the required-stock four-asset gate")
    if int(manifest.get("analysis_fallback_count") or 0) > int(
        manifest.get("analysis_fallback_allowed") or 0
    ):
        raise RuntimeError("cached full-site analysis coverage is already outside its gate")
    return manifest


def merge_manifest(
    static_dir: Path,
    manifest: dict[str, Any],
    entries: list[dict[str, Any]],
    *,
    kind: str,
    details: dict[str, Any],
) -> None:
    ordered_urls = list(manifest.get("urls") or [])
    positions = {str(row.get("url")): idx for idx, row in enumerate(ordered_urls)}
    for entry in entries:
        url = str(entry.get("url") or "")
        if url in positions:
            ordered_urls[positions[url]] = entry
        else:
            positions[url] = len(ordered_urls)
            ordered_urls.append(entry)
    updated = dict(manifest)
    updates = dict(updated.get("incremental_updates") or {})
    updates[kind] = {"generated_at": _utc_now(), **details}
    updated.update(
        {
            "count": len(ordered_urls),
            "urls": ordered_urls,
            "incremental_updates": updates,
            f"{kind}_patch_generated_at": updates[kind]["generated_at"],
            **{f"{kind}_patch_{key}": value for key, value in details.items()},
        }
    )
    write_json(static_dir / "_manifest.json", updated)


def export_kline_patch(
    db,
    static_dir: Path,
    manifest: dict[str, Any],
    *,
    min_stock_count: int,
    required_stock_id: str,
) -> dict[str, Any]:
    target, market_session = resolve_scheduled_target("market-close")
    snapshot = scheduled_data_snapshot(db, target)
    validation = validate_market_close_snapshot(
        snapshot,
        min_stock_count=min_stock_count,
        min_kline_stocks=min_stock_count,
        require_institutional=False,
    )
    if not validation.get("ok"):
        raise RuntimeError("market-close K-line gate failed: " + "; ".join(validation.get("errors") or []))

    stock_ids = all_market_stock_ids(db)
    validate_market_stock_universe(
        stock_ids,
        minimum=min_stock_count,
        required_stock_ids=[required_stock_id],
    )
    exporter = StaticApiExporter(static_dir)
    latest_target_count = 0
    missing_base_files: list[str] = []
    required_latest_ok = False
    for idx, stock_id in enumerate(stock_ids, start=1):
        daily_url = f"/api/stocks/{stock_id}/kline?limit=360&tf=D"
        base_path = static_dir / f"{api_slug_strict(daily_url)}.json"
        if base_path.is_symlink():
            raise RuntimeError(f"unsafe stock K-line base file: {daily_url}")
        if not base_path.exists():
            missing_base_files.append(stock_id)
            continue
        base_payload = _read_json(base_path)
        daily_bars = get_kline_series(
            db,
            stock_id,
            limit=2880,
            tf="D",
            is_global=False,
            assume_schema_ready=True,
        )
        if not daily_bars:
            raise RuntimeError(f"{stock_id}: no valid daily bars for incremental K-line export")
        latest_date = str(daily_bars[-1].get("date") or "")[:10]
        if latest_date == target.isoformat():
            latest_target_count += 1
        if stock_id == required_stock_id:
            required_latest_ok = latest_date == target.isoformat()
        metadata = {
            "is_global": bool(base_payload.get("is_global")),
            "market": base_payload.get("market") or "TW",
            "currency": base_payload.get("currency") or "TWD",
        }
        for timeframe, limit in (("D", 360), ("W", 200), ("M", 120)):
            payload = stock_kline_payload_from_daily(
                db,
                stock_id,
                daily_bars=daily_bars,
                limit=limit,
                tf=timeframe,
                metadata=metadata,
                name=str(base_payload.get("name") or stock_id),
                theme=base_payload.get("theme"),
                valuation_tier=base_payload.get("valuation_tier"),
            )
            if int(payload.get("count") or 0) <= 0:
                raise RuntimeError(f"{stock_id} {timeframe}: incremental payload is empty")
            exporter.record(
                f"/api/stocks/{stock_id}/kline?limit={limit}&tf={timeframe}",
                payload,
                source="incremental_kline",
            )
        if idx % 250 == 0:
            print(f"[incremental-kline] {idx}/{len(stock_ids)}", flush=True)

    allowed_missing = max(5, (len(stock_ids) + 99) // 100)
    if len(missing_base_files) > allowed_missing:
        raise RuntimeError(
            f"cached snapshot missing {len(missing_base_files)} stock K-line bases "
            f"(allowed {allowed_missing}); samples={missing_base_files[:5]}"
        )
    if not required_latest_ok:
        raise RuntimeError(f"required stock {required_stock_id} does not have target K-line {target}")
    required_urls = [
        f"/api/stocks/{required_stock_id}/kline?limit=360&tf=D",
        f"/api/stocks/{required_stock_id}/kline?limit=200&tf=W",
        f"/api/stocks/{required_stock_id}/kline?limit=120&tf=M",
    ]
    by_url = {str(entry.get("url")): entry for entry in exporter.urls}
    if any(url not in by_url for url in required_urls):
        raise RuntimeError(f"required stock {required_stock_id} incremental assets are incomplete")
    details = {
        "as_of": target.isoformat(),
        "stock_count": len(stock_ids) - len(missing_base_files),
        "target_date_stock_count": latest_target_count,
        "missing_base_stock_count": len(missing_base_files),
        "required_stock_id": required_stock_id,
        "market_session": market_session,
    }
    merge_manifest(static_dir, manifest, exporter.urls, kind="kline", details=details)
    return details


def patch_stock_etf_exposure(db, static_dir: Path, manifest: dict[str, Any]) -> int:
    """Refresh reverse lookup without recomputing strategy, charts or valuations.

    Reuse existing filenames and source/fallback provenance. Never promote a
    fallback analysis to computed merely because its ETF section was refreshed.
    """
    preloaded_etf = (
        preload_etf_exposure_by_stock(db)
        if db is not None and stock_etf_exposure is _DEFAULT_STOCK_ETF_EXPOSURE
        else None
    )
    count = 0
    seen: set[str] = set()
    for entry in manifest.get("urls") or []:
        url = str(entry.get("url") or "")
        match = re.fullmatch(r"/api/stocks/([0-9A-Za-z]+)/analysis", url)
        if not match:
            continue
        if url in seen:
            raise RuntimeError(f"duplicate stock analysis URL: {url}")
        seen.add(url)
        name = f"{api_slug_strict(url)}.json"
        if entry.get("file") != name:
            raise RuntimeError(f"noncanonical stock analysis filename: {url}")
        path = static_dir / name
        if path.is_symlink():
            raise RuntimeError(f"unsafe stock analysis file: {url}")
        payload = _read_json(path)
        stock_id = match.group(1)
        if str(payload.get("stock_id") or "") != stock_id:
            raise RuntimeError(f"stock analysis identity mismatch: {url}")
        if entry.get("source") == "fallback":
            continue
        if preloaded_etf is not None:
            exposure = preloaded_etf.get(stock_id)
            if exposure is None:
                exposure = empty_etf_exposure(stock_id)
        else:
            exposure = stock_etf_exposure(db, stock_id)
        if str(exposure.get("stock_id") or "") != stock_id:
            raise RuntimeError(f"ETF exposure identity mismatch: {url}")
        if payload.get("etf") != exposure:
            payload["etf"] = exposure
            write_json(path, payload)
        count += 1
    if not seen:
        raise RuntimeError("ETF patch requires existing stock analysis assets")
    return count


def export_etf_patch(db, static_dir: Path, manifest: dict[str, Any]) -> dict[str, Any]:
    strategy_path = static_dir / f"{api_slug_strict('/api/market/strategy-lab')}.json"
    strategy = _read_json(strategy_path) if strategy_path.exists() else {}
    strategy_decisions = {
        str(row.get("stock_id")): row
        for row in (strategy.get("stock_decisions") or [])
        if row.get("stock_id")
    }
    exporter = StaticApiExporter(static_dir)
    recommendations = export_etf_static_assets(
        exporter,
        db,
        strategy_decisions=strategy_decisions,
        strategy_as_of=strategy.get("as_of"),
        require_toolkit=True,
    )
    fallback_entries = [entry for entry in exporter.urls if entry.get("source") == "fallback"]
    if fallback_entries:
        raise RuntimeError(
            "ETF incremental export produced fallback assets: "
            + ", ".join(str(entry.get("url")) for entry in fallback_entries[:5])
        )
    items = list(recommendations.get("items") or [])
    passive_count = sum(1 for row in items if not row.get("is_active"))
    if len(items) < 20 or passive_count < 5:
        raise RuntimeError(
            f"ETF recommendation coverage too small: total={len(items)}, passive={passive_count}"
        )
    exposure_count = patch_stock_etf_exposure(db, static_dir, manifest)
    details = {
        "stock_exposure_count": exposure_count,
        "as_of": recommendations.get("as_of"),
        "holdings_latest_date": recommendations.get("holdings_latest_date"),
        "recommendation_count": len(items),
        "passive_recommendation_count": passive_count,
        "strategy_as_of": recommendations.get("strategy_as_of"),
    }
    merge_manifest(static_dir, manifest, exporter.urls, kind="etf", details=details)
    return details


def main() -> int:
    parser = argparse.ArgumentParser(description="Patch a cached production Pages snapshot.")
    parser.add_argument("--kind", choices=("kline", "etf"), required=True)
    parser.add_argument("--site-dir", type=Path, default=Path("frontend/dist"))
    parser.add_argument("--min-stock-count", type=int, default=1800)
    parser.add_argument("--required-stock-id", default="8358")
    args = parser.parse_args()
    static_dir = args.site_dir / "static-api"
    manifest = load_base_manifest(static_dir, min_stock_count=args.min_stock_count)
    init_database_schema()
    db = SessionLocal()
    try:
        if args.kind == "kline":
            result = export_kline_patch(
                db,
                static_dir,
                manifest,
                min_stock_count=args.min_stock_count,
                required_stock_id=str(args.required_stock_id),
            )
        else:
            result = export_etf_patch(db, static_dir, manifest)
        print(json.dumps({"status": "success", "kind": args.kind, **result}, ensure_ascii=False), flush=True)
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
