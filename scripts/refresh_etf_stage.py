#!/usr/bin/env python3
"""Refresh tracked ETF holdings as an independent scheduled SQLite writer."""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import text

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.database import SessionLocal, init_database_schema
from backend.services.etf_holdings_loader import (
    classify_holding_freshness,
    etf_data_status,
    import_github_active_etf_history,
    load_etf_holdings,
    load_etf_list,
    select_tracked_etf_ids,
    valid_kline_session_dates,
)
from backend.services.etf_toolkit import load_etf_dividend_calendar, refresh_etf_price_history
from backend.services.scheduled_refresh import TAIPEI_TZ, resolve_scheduled_target


def persistence_contract(
    *,
    errors: list[str],
    holdings_ok: bool,
    dividend_ok: bool,
    price_ok: bool,
    target_rows_committed: int,
) -> dict[str, Any]:
    """Classify an ETF candidate without weakening the publication gate."""
    publishable = not errors
    safe_partial = bool(
        not publishable
        and holdings_ok
        and dividend_ok
        and not price_ok
        and target_rows_committed > 0
    )
    return {
        "persistence_class": (
            "publishable" if publishable else ("cacheable_partial" if safe_partial else "reject")
        ),
        "safe_partial_persist": safe_partial,
        "safe_partial_reasons": (
            [
                "ETF target-session rows were committed, but the 90% price freshness gate "
                "did not pass; retain the candidate database for the next retry without publishing it"
            ]
            if safe_partial
            else []
        ),
        "target_rows_committed": max(0, int(target_rows_committed)),
    }


def _write_report(report: dict[str, Any], output: Path) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2, default=str), flush=True)
    summary_path = os.getenv("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    with open(summary_path, "a", encoding="utf-8") as handle:
        handle.write(
            "\n".join(
                [
                    "## Daily ETF holdings refresh",
                    "",
                    f"- Status: **{report.get('status')}**",
                    f"- Expected market date: `{report.get('target_date')}`",
                    f"- Requested / loaded: `{report.get('etf_requested', 0)}` / `{report.get('etf_loaded', 0)}`",
                    f"- Exact-date disclosures: `{report.get('target_date_etfs', 0)}`",
                    f"- Latest disclosure: `{report.get('latest_date')}`",
                    f"- Active / passive tracked: `{report.get('active_count', 0)}` / `{report.get('passive_count', 0)}`",
                    f"- Current ETF prices: `{(report.get('price_history') or {}).get('freshness', {}).get('current_etf_count', 0)}` / `{(report.get('price_history') or {}).get('freshness', {}).get('eligible_etf_count', 0)}`",
                    f"- Dividend coverage: `{(report.get('dividend_calendar') or {}).get('covered_etfs', 0)}` / `{(report.get('dividend_calendar') or {}).get('tracked_etfs', 0)}`",
                    f"- Persistence: `{report.get('persistence_class', 'reject')}`",
                ]
            )
            + "\n"
        )


def run_refresh(*, passive_limit: int, max_workers: int, min_loaded_ratio: float) -> dict[str, Any]:
    started_at = datetime.now(TAIPEI_TZ).isoformat(timespec="seconds")
    target, market_session = resolve_scheduled_target("market-close")
    init_database_schema()
    db = SessionLocal()
    try:
        before = etf_data_status(db)
        list_result = load_etf_list(db)
        if int(before.get("snapshot_days") or 0) < 2:
            history_result = import_github_active_etf_history(db)
        else:
            history_result = None
        tracked_ids = select_tracked_etf_ids(
            db,
            include_passive=True,
            passive_limit=passive_limit,
        )
        basic_rows = db.execute(
            text("SELECT etf_id, is_active FROM etf_basic")
        ).fetchall()
        active_by_id = {str(etf_id): bool(is_active) for etf_id, is_active in basic_rows}
        load_result = load_etf_holdings(
            db,
            etf_ids=tracked_ids,
            include_passive=False,
            passive_limit=0,
            max_workers=max_workers,
        )
        try:
            price_history = refresh_etf_price_history(
                db,
                etf_ids=tracked_ids,
                as_of=target,
                max_workers=max_workers,
            )
        except Exception as exc:
            db.rollback()
            price_history = {"status": "failed", "error": str(exc)[:300]}
        try:
            dividend_calendar = load_etf_dividend_calendar(
                db,
                etf_ids=tracked_ids,
                as_of=target,
            )
        except Exception as exc:
            db.rollback()
            dividend_calendar = {"status": "failed", "error": str(exc)[:300]}
        date_rows = db.execute(
            text("SELECT etf_id, MAX(date) FROM etf_holdings GROUP BY etf_id")
        ).fetchall()
        latest_by_id = {str(etf_id): str(latest)[:10] for etf_id, latest in date_rows if latest}
        session_dates = valid_kline_session_dates(db, up_to=target)
        distribution: dict[str, int] = {}
        recent_count = 0
        for etf_id in tracked_ids:
            latest = latest_by_id.get(etf_id)
            if not latest:
                continue
            distribution[latest] = distribution.get(latest, 0) + 1
            _lag, freshness, _used_sessions = classify_holding_freshness(
                latest,
                target,
                session_dates=session_dates,
            )
            if freshness in {"current", "recent"}:
                recent_count += 1
        requested = int(load_result.get("etf_requested") or 0)
        loaded = int(load_result.get("etf_loaded") or 0)
        minimum_loaded = max(20, math.ceil(max(requested, 1) * min_loaded_ratio))
        errors: list[str] = []
        if len(tracked_ids) < 20:
            errors.append(f"tracked ETF universe {len(tracked_ids)} < 20")
        if loaded < minimum_loaded:
            errors.append(f"current refresh loaded {loaded}/{requested}; required {minimum_loaded}")
        if recent_count < math.ceil(max(len(tracked_ids), 1) * 0.8):
            errors.append(
                f"only {recent_count}/{len(tracked_ids)} ETFs have a disclosure within two trading sessions"
            )
        if not bool(price_history.get("coverage_ok")):
            errors.extend(str(value) for value in (price_history.get("errors") or ["ETF price freshness gate failed"]))
        if dividend_calendar.get("status") != "success" or int(dividend_calendar.get("covered_etfs") or 0) < len(tracked_ids):
            errors.append(
                "ETF dividend coverage is incomplete: "
                f"{int(dividend_calendar.get('covered_etfs') or 0)}/{len(tracked_ids)}"
            )
        status_after = etf_data_status(db)
        target_rows_committed = int(
            ((price_history.get("target_fetch") or {}).get("rows_upserted")) or 0
        )
        holdings_ok = (
            len(tracked_ids) >= 20
            and loaded >= minimum_loaded
            and recent_count >= math.ceil(max(len(tracked_ids), 1) * 0.8)
        )
        dividend_ok = (
            dividend_calendar.get("status") == "success"
            and int(dividend_calendar.get("covered_etfs") or 0) >= len(tracked_ids)
        )
        price_ok = bool(price_history.get("coverage_ok"))
        persistence = persistence_contract(
            errors=errors,
            holdings_ok=holdings_ok,
            dividend_ok=dividend_ok,
            price_ok=price_ok,
            target_rows_committed=target_rows_committed,
        )
        return {
            "status": "failed" if errors else "success",
            **persistence,
            "started_at": started_at,
            "finished_at": datetime.now(TAIPEI_TZ).isoformat(timespec="seconds"),
            "target_date": target.isoformat(),
            "market_session": market_session,
            "list": list_result,
            "history": history_result,
            "price_history": price_history,
            "dividend_calendar": dividend_calendar,
            "status_before": before,
            "status_after": status_after,
            **load_result,
            "tracked_count": len(tracked_ids),
            "active_count": sum(1 for etf_id in tracked_ids if active_by_id.get(etf_id)),
            "passive_count": sum(1 for etf_id in tracked_ids if not active_by_id.get(etf_id)),
            "latest_date": max(latest_by_id.values()) if latest_by_id else None,
            "target_date_etfs": distribution.get(target.isoformat(), 0),
            "recent_disclosure_etfs": recent_count,
            "recent_disclosure_max_lag_sessions": 2,
            "date_distribution": dict(sorted(distribution.items(), reverse=True)),
            "minimum_loaded": minimum_loaded,
            "errors": errors,
        }
    finally:
        db.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Refresh active and large passive ETF holdings.")
    parser.add_argument("--passive-limit", type=int, default=30)
    parser.add_argument("--max-workers", type=int, default=4)
    parser.add_argument("--min-loaded-ratio", type=float, default=0.8)
    parser.add_argument("--output", type=Path, default=Path("artifacts/etf-refresh.json"))
    args = parser.parse_args()
    try:
        report = run_refresh(
            passive_limit=max(0, args.passive_limit),
            max_workers=max(1, min(args.max_workers, 6)),
            min_loaded_ratio=max(0.0, min(args.min_loaded_ratio, 1.0)),
        )
    except Exception as exc:
        report = {
            "status": "failed",
            "persistence_class": "reject",
            "safe_partial_persist": False,
            "safe_partial_reasons": [],
            "target_rows_committed": 0,
            "finished_at": datetime.now(TAIPEI_TZ).isoformat(timespec="seconds"),
            "errors": [str(exc)[:1000]],
        }
    _write_report(report, args.output)
    return 0 if report.get("status") == "success" else 1


if __name__ == "__main__":
    raise SystemExit(main())
