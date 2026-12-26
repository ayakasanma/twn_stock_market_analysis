from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import text

from backend.database import SessionLocal, init_database_schema
from backend.config import get_settings
from backend.services.data_quality import audit_and_repair_kline_data
from backend.services.public_data_loader import load_twse_public_data
from backend.services.refresh_pipeline import catch_up_market_data, refresh_mainforce_latest
from backend.services.sinotrade_market_loader import load_stock_list_free
from backend.services.sinotrade_chip_loader import (
    LATEST_SNAPSHOT_MIN_ROWS,
    SNAPSHOT_ROW_FLOOR_POLICY,
    load_sinotrade_daily_chip,
    load_sinotrade_daily_chip_history,
)
from backend.services.scheduled_refresh import (
    TAIPEI_TZ,
    missing_mainforce_stock_ids,
    resolve_scheduled_target,
    scheduled_data_snapshot,
    validate_mainforce_snapshot,
    validate_market_close_snapshot,
)


def _progress(message: str, pct: int) -> None:
    print(f"[{pct:3d}%] {message}", flush=True)


def _format_stock_list_error(stock_list: dict[str, Any], listed_total: int, minimum: int) -> str:
    details: list[str] = []
    if stock_list.get("error"):
        details.append(f"error={stock_list['error']}")
    source_errors = stock_list.get("source_errors")
    if source_errors:
        details.append(f"source_errors={source_errors}")
    suffix = f" ({'; '.join(details)})" if details else ""
    return f"official stock list returned {listed_total} < {minimum}{suffix}"


def should_retry_mainforce_attempt(
    latest_summary: dict[str, Any] | None,
    target_iso: str,
) -> tuple[bool, str]:
    """Decide whether a failed mainforce attempt is worth sleeping and retrying.

    When Sinotrade already returned HTTP 200 for every stock (`failed_count == 0`)
    and every loaded stock carried `target_iso` (no lagged prior-day pages), the
    remaining shortfall is deterministic density/empty filtering rather than a
    transient outage or publication lag. Sleeping 10 billed minutes and rescanning
    1,950+ stocks would return the exact same count.
    """
    if not isinstance(latest_summary, dict):
        return True, "missing_attempt_summary"
    requested = int(latest_summary.get("stocks_requested") or 0)
    loaded = int(latest_summary.get("stocks_loaded") or 0)
    failed = int(latest_summary.get("failed_count") or 0)
    source_counts = latest_summary.get("source_date_counts") or {}
    if requested <= 0 or loaded <= 0:
        return True, "upstream_not_published"
    if failed > 0:
        return True, "transient_network_failures"
    other_dates = [
        str(day)[:10]
        for day, count in source_counts.items()
        if str(day)[:10] != target_iso and int(count or 0) > 0
    ]
    if other_dates:
        return True, "upstream_source_date_lag"
    if int(source_counts.get(target_iso) or 0) < loaded:
        return True, "incomplete_target_date_counts"
    return False, "deterministic_same_date_shortfall_without_network_errors"


def _volume_row_floors(db, stock_ids: list[str], target_iso: str) -> dict[str, int]:
    if not stock_ids:
        return {}
    floors: dict[str, int] = {}
    chunk_size = 500
    for idx in range(0, len(stock_ids), chunk_size):
        chunk = stock_ids[idx : idx + chunk_size]
        placeholders = ",".join(f":s{n}" for n in range(len(chunk)))
        params: dict[str, Any] = {"d": target_iso}
        for n, sid in enumerate(chunk):
            params[f"s{n}"] = sid
        rows = db.execute(
            text(
                f"""
                SELECT stock_id, volume
                FROM kline_technical
                WHERE date=:d AND stock_id IN ({placeholders})
                  AND open>0 AND high>0 AND low>0 AND close>0 AND volume>0
                """
            ),
            params,
        ).fetchall()
        for sid, vol in rows:
            vol_int = int(float(vol or 0))
            floors[str(sid)] = (
                LATEST_SNAPSHOT_MIN_ROWS
                if vol_int >= LATEST_SNAPSHOT_MIN_ROWS
                else max(1, vol_int)
            )
    return {sid: floors.get(sid, LATEST_SNAPSHOT_MIN_ROWS) for sid in stock_ids}


def _merge_delta_mainforce_summary(
    base_summary: dict[str, Any],
    delta_summary: dict[str, Any],
    *,
    target_iso: str,
) -> dict[str, Any]:
    base_target = int((base_summary.get("source_date_counts") or {}).get(target_iso) or 0)
    delta_target = int((delta_summary.get("source_date_counts") or {}).get(target_iso) or 0)
    combined_target = base_target + delta_target
    merged_source_counts: dict[str, int] = {}
    for day, count in (delta_summary.get("source_date_counts") or {}).items():
        day_key = str(day)[:10]
        if day_key != target_iso:
            merged_source_counts[day_key] = int(count or 0)
    if combined_target > 0:
        merged_source_counts[target_iso] = combined_target
    return {
        **base_summary,
        "stocks_requested": int(base_summary.get("stocks_requested") or 0),
        "stocks_loaded": combined_target,
        "failed_count": int(delta_summary.get("failed_count") or 0),
        "stocks_empty_or_untrusted": int(delta_summary.get("stocks_empty_or_untrusted") or 0),
        "stocks_below_required_rows": max(
            int(base_summary.get("stocks_below_required_rows") or 0),
            int(delta_summary.get("stocks_below_required_rows") or 0),
        ),
        "row_floor_policy": str(
            delta_summary.get("row_floor_policy")
            or base_summary.get("row_floor_policy")
            or SNAPSHOT_ROW_FLOOR_POLICY
        ),
        "source_date_counts": merged_source_counts,
        "delta_retry": True,
        "delta_stocks_requested": int(delta_summary.get("stocks_requested") or 0),
        "delta_stocks_loaded": delta_target,
    }


def _write_report(report: dict[str, Any], output: Path) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2, default=str), flush=True)

    summary_path = os.getenv("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    validation = report.get("validation") or {}
    snapshot = report.get("after") or report.get("before") or {}
    lines = [
        f"## Daily SQLite refresh: `{report.get('stage')}`",
        "",
        f"- Status: **{report.get('status')}**",
        f"- Taiwan date: `{report.get('target_date')}`",
        f"- Trading session: `{bool((report.get('market_session') or {}).get('is_trading_day'))}`",
        f"- Latest valid K-line: `{snapshot.get('latest_valid_kline_date')}` ({snapshot.get('target_kline_stocks', 0)} stocks)",
        f"- Latest institutional: `{snapshot.get('latest_institutional_date')}` ({snapshot.get('target_institutional_stocks', 0)} stocks)",
        f"- Latest mainforce: `{snapshot.get('latest_mainforce_date')}` ({snapshot.get('target_mainforce_stocks', 0)} stocks)",
        "- Mainforce density: "
        f"full `{snapshot.get('target_mainforce_full_density_stocks', 0)}`, "
        f"sparse-valid `{snapshot.get('target_mainforce_sparse_valid_stocks', 0)}`, "
        f"below-required `{snapshot.get('target_mainforce_below_required_stocks', 0)}`",
    ]
    errors = validation.get("errors") or report.get("errors") or []
    if errors:
        lines.extend(["", "### Validation failures", *[f"- {error}" for error in errors]])
    with open(summary_path, "a", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")


def run_stage(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    target, session_status = resolve_scheduled_target(args.stage)
    target_iso = target.isoformat()
    started_at = datetime.now(TAIPEI_TZ).isoformat(timespec="seconds")
    report: dict[str, Any] = {
        "stage": args.stage,
        "target_date": target_iso,
        "started_at": started_at,
        "market_session": session_status,
        "attempts": [],
    }

    init_database_schema()
    db = SessionLocal()
    try:
        before_snapshot = scheduled_data_snapshot(db, target)
        report["before"] = before_snapshot
        if getattr(args, "skip_if_already_valid", False):
            if args.stage == "market-close":
                pre_validation = validate_market_close_snapshot(
                    before_snapshot,
                    min_stock_count=args.min_stock_count,
                    min_kline_ratio=args.min_kline_ratio,
                    min_institutional_ratio=args.min_institutional_ratio,
                    min_kline_stocks=args.min_kline_stocks,
                    min_institutional_stocks=args.min_institutional_stocks,
                    require_institutional=False,
                )
            elif args.stage == "mainforce":
                pre_market = validate_market_close_snapshot(
                    before_snapshot,
                    min_stock_count=args.min_stock_count,
                    min_kline_ratio=args.min_kline_ratio,
                    min_institutional_ratio=args.min_institutional_ratio,
                    min_kline_stocks=args.min_kline_stocks,
                    min_institutional_stocks=args.min_institutional_stocks,
                    require_institutional=True,
                )
                pre_mainforce = validate_mainforce_snapshot(
                    before_snapshot,
                    min_stock_count=args.min_stock_count,
                    min_mainforce_ratio=args.min_mainforce_ratio,
                    min_mainforce_stocks=args.min_mainforce_stocks,
                )
                pre_validation = {
                    "ok": pre_market["ok"] and pre_mainforce["ok"],
                    "errors": [*pre_market["errors"], *pre_mainforce["errors"]],
                }
            else:
                pre_validation = {"ok": False, "errors": []}
            if pre_validation["ok"]:
                report["after"] = before_snapshot
                report["validation"] = pre_validation
                report["skipped_refresh"] = True
                report["status"] = "success"
                return 0, report

        first_mainforce_summary: dict[str, Any] | None = None
        for attempt in range(1, args.attempts + 1):
            attempt_result: dict[str, Any] = {"attempt": attempt}
            try:
                if args.stage in {"market-close", "mainforce"}:
                    stock_list = load_stock_list_free(db)
                    attempt_result["stock_list"] = stock_list
                    listed_total = int(stock_list.get("twse_tpex_total") or 0)
                    if listed_total < args.min_stock_count:
                        raise RuntimeError(
                            _format_stock_list_error(
                                stock_list,
                                listed_total,
                                args.min_stock_count,
                            )
                        )
                if args.stage == "market-close":
                    attempt_result["market"] = catch_up_market_data(db, progress_cb=_progress)
                    attempt_result["data_quality"] = audit_and_repair_kline_data(
                        db,
                        fix=True,
                        lookback_days=60,
                    )
                elif args.stage == "mainforce":
                    # Re-check the official same-day market bundle first. The
                    # 16:20 stage must not assume that the earlier close job
                    # already received the final TWSE/TPEx institutional file.
                    attempt_result["market_prerequisite"] = load_twse_public_data(
                        db,
                        target,
                        target,
                        max_workers=get_settings().data_refresh_max_workers,
                    )
                    prerequisite_snapshot = scheduled_data_snapshot(db, target)
                    prerequisite_validation = validate_market_close_snapshot(
                        prerequisite_snapshot,
                        min_stock_count=args.min_stock_count,
                        min_kline_ratio=args.min_kline_ratio,
                        min_institutional_ratio=args.min_institutional_ratio,
                        min_kline_stocks=args.min_kline_stocks,
                        min_institutional_stocks=args.min_institutional_stocks,
                    )
                    attempt_result["market_prerequisite_snapshot"] = prerequisite_snapshot
                    attempt_result["market_prerequisite_validation"] = prerequisite_validation
                    report["after"] = prerequisite_snapshot
                    if not prerequisite_validation["ok"]:
                        raise RuntimeError(
                            "market prerequisite failed: "
                            + "; ".join(prerequisite_validation["errors"])
                        )

                    active_count = int(prerequisite_snapshot.get("target_kline_stocks") or 0)
                    missing_target = (
                        missing_mainforce_stock_ids(db, target)
                        if attempt > 1 and first_mainforce_summary is not None
                        else []
                    )
                    can_delta_retry = bool(
                        attempt > 1
                        and first_mainforce_summary is not None
                        and 0 < len(missing_target) < active_count
                        and int(first_mainforce_summary.get("stocks_requested") or 0) >= active_count
                        and str(first_mainforce_summary.get("row_floor_policy") or "")
                        == SNAPSHOT_ROW_FLOOR_POLICY
                        and int(first_mainforce_summary.get("stocks_below_required_rows") or 0) == 0
                    )
                    if can_delta_retry:
                        workers = max(1, min(6, int(get_settings().data_refresh_max_workers or 4)))
                        row_floors = _volume_row_floors(db, missing_target, target_iso)
                        delta_latest = load_sinotrade_daily_chip(
                            db,
                            missing_target,
                            max_workers=workers,
                            minimum_rows_by_stock=row_floors,
                            expected_trade_date=target,
                        )
                        combined_latest = _merge_delta_mainforce_summary(
                            first_mainforce_summary,
                            delta_latest,
                            target_iso=target_iso,
                        )
                        attempt_result["mainforce"] = {
                            "latest": combined_latest,
                            "delta": delta_latest,
                        }
                        first_mainforce_summary = combined_latest
                    else:
                        mainforce = refresh_mainforce_latest(db, progress_cb=_progress, as_of=target)
                        # The selected IDs are reused by the full pipeline but are noisy
                        # diagnostic output for a scheduled all-market refresh.
                        mainforce.pop("stock_ids", None)
                        attempt_result["mainforce"] = mainforce
                        if isinstance(mainforce.get("latest"), dict):
                            first_mainforce_summary = dict(mainforce["latest"])

                    # A delayed/missed cron should not leave yesterday empty
                    # until its stock reaches the weekly rotation. Repair only
                    # the immediately preceding effective market session and
                    # only stocks with no snapshot at all.
                    previous_dates = prerequisite_snapshot.get("baseline_dates") or []
                    if previous_dates:
                        previous_date = datetime.fromisoformat(str(previous_dates[0])).date()
                        missing_previous = missing_mainforce_stock_ids(db, previous_date)
                        if missing_previous:
                            catch_up = load_sinotrade_daily_chip_history(
                                db,
                                missing_previous,
                                start_date=previous_date,
                                end_date=previous_date,
                                weekdays_only=True,
                            )
                            items = catch_up.pop("items", [])
                            catch_up["result_items"] = len(items)
                            catch_up["failed_items"] = sum(
                                1 for row in items if row.get("error")
                            )
                            catch_up["no_data_items"] = sum(
                                1 for row in items if row.get("skipped")
                            )
                            catch_up["target_date"] = previous_date.isoformat()
                            catch_up["missing_stocks_before"] = len(missing_previous)
                            attempt_result["previous_session_catch_up"] = catch_up

                snapshot = scheduled_data_snapshot(db, target)
                if args.stage == "market-close":
                    validation = validate_market_close_snapshot(
                        snapshot,
                        min_stock_count=args.min_stock_count,
                        min_kline_ratio=args.min_kline_ratio,
                        min_institutional_ratio=args.min_institutional_ratio,
                        min_kline_stocks=args.min_kline_stocks,
                        min_institutional_stocks=args.min_institutional_stocks,
                        require_institutional=False,
                    )
                elif args.stage == "mainforce":
                    validation = validate_mainforce_snapshot(
                        snapshot,
                        min_stock_count=args.min_stock_count,
                        min_mainforce_ratio=args.min_mainforce_ratio,
                        min_mainforce_stocks=args.min_mainforce_stocks,
                        current_run=(attempt_result.get("mainforce") or {}).get("latest"),
                    )
                else:
                    market_validation = validate_market_close_snapshot(
                        snapshot,
                        min_stock_count=args.min_stock_count,
                        min_kline_ratio=args.min_kline_ratio,
                        min_institutional_ratio=args.min_institutional_ratio,
                        min_kline_stocks=args.min_kline_stocks,
                        min_institutional_stocks=args.min_institutional_stocks,
                        require_institutional=True,
                    )
                    mainforce_validation = validate_mainforce_snapshot(
                        snapshot,
                        min_stock_count=args.min_stock_count,
                        min_mainforce_ratio=args.min_mainforce_ratio,
                        min_mainforce_stocks=args.min_mainforce_stocks,
                    )
                    validation = {
                        "ok": market_validation["ok"] and mainforce_validation["ok"],
                        "errors": [
                            *market_validation["errors"],
                            *mainforce_validation["errors"],
                        ],
                        "market": market_validation,
                        "mainforce": mainforce_validation,
                    }
                attempt_result["snapshot"] = snapshot
                attempt_result["validation"] = validation
                report["attempts"].append(attempt_result)
                report["after"] = snapshot
                report["validation"] = validation
                if validation["ok"]:
                    report["status"] = "success"
                    return 0, report
            except Exception as exc:
                db.rollback()
                attempt_result["error"] = str(exc)[:1000]
                report["attempts"].append(attempt_result)
                report["validation"] = {"ok": False, "errors": [attempt_result["error"]]}

            if attempt < args.attempts:
                if args.stage == "mainforce":
                    retry_ok, retry_reason = should_retry_mainforce_attempt(
                        (attempt_result.get("mainforce") or {}).get("latest"),
                        target_iso,
                    )
                    attempt_result["retry_decision"] = retry_reason
                    if not retry_ok:
                        print(
                            f"Skipping remaining mainforce retry ({retry_reason}) to avoid "
                            "redundant full-market scans.",
                            flush=True,
                        )
                        break
                if args.retry_seconds > 0:
                    print(
                        f"Stage validation failed; retrying in {args.retry_seconds} seconds "
                        f"({attempt}/{args.attempts})",
                        flush=True,
                    )
                    time.sleep(args.retry_seconds)

        report["status"] = "failed"
        return 1, report
    finally:
        report["finished_at"] = datetime.now(TAIPEI_TZ).isoformat(timespec="seconds")
        db.close()


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run one lightweight post-close SQLite refresh stage without static export."
    )
    parser.add_argument(
        "--stage",
        choices=["market-close", "mainforce", "final-validate"],
        required=True,
    )
    parser.add_argument("--attempts", type=int, default=1)
    parser.add_argument("--retry-seconds", type=int, default=0)
    parser.add_argument("--skip-if-already-valid", action="store_true")
    parser.add_argument("--min-stock-count", type=int, default=1800)
    parser.add_argument("--min-kline-ratio", type=float, default=0.95)
    parser.add_argument("--min-institutional-ratio", type=float, default=0.90)
    parser.add_argument("--min-mainforce-ratio", type=float, default=0.95)
    parser.add_argument("--min-kline-stocks", type=int, default=1800)
    parser.add_argument("--min-institutional-stocks", type=int, default=1600)
    parser.add_argument("--min-mainforce-stocks", type=int, default=1700)
    parser.add_argument("--output", type=Path, default=Path("artifacts/daily-refresh.json"))
    args = parser.parse_args()
    args.attempts = max(1, int(args.attempts))
    args.retry_seconds = max(0, int(args.retry_seconds))

    try:
        exit_code, report = run_stage(args)
    except Exception as exc:
        report = {
            "stage": args.stage,
            "status": "failed",
            "finished_at": datetime.now(TAIPEI_TZ).isoformat(timespec="seconds"),
            "errors": [str(exc)[:1000]],
        }
        exit_code = 1
    _write_report(report, args.output)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
