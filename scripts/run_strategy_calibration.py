#!/usr/bin/env python3
"""Read-only CLI for nested walk-forward strategy calibration & candidate discovery.

Writes <output-dir>/calibration_report.json ("strategy-calibration-v1", strict
allow_nan=False) and <output-dir>/calibration_report.md without mutating the
target SQLite database or its sidecars.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sqlite3
import sys

from sqlalchemy.exc import SQLAlchemyError

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from backend.services.strategy_optimizer import (  # noqa: E402
    STRATEGY_LAB_FAMILY_NAMES,
    render_calibration_markdown,
    run_walk_forward_calibration,
)
from backend.services.strategy_regression import _sanitize_json  # noqa: E402


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Run strictly read-only nested walk-forward calibration, market_view "
            "factor calibration, 12-screener calibration, and candidate strategy discovery."
        )
    )
    parser.add_argument(
        "--database",
        required=True,
        help="Path to SQLite database file (opened strictly read-only).",
    )
    parser.add_argument(
        "--output-dir",
        required=True,
        help="Directory where calibration_report.json and calibration_report.md will be written.",
    )
    parser.add_argument(
        "--as-of",
        default=None,
        help="Point-in-time cutoff date (YYYY-MM-DD). Defaults to latest valid kline date.",
    )
    parser.add_argument(
        "--families",
        default=None,
        help=(
            "Optional comma-separated subset of Strategy Lab families. "
            f"Valid families: {', '.join(STRATEGY_LAB_FAMILY_NAMES)}"
        ),
    )
    parser.add_argument(
        "--skip-screeners",
        action="store_true",
        default=False,
        help="Skip non-Strategy-Lab 12-screener calibration.",
    )
    parser.add_argument(
        "--skip-candidates",
        action="store_true",
        default=False,
        help="Skip predeclared candidate strategy discovery.",
    )
    parser.add_argument(
        "--include-adjusted",
        action="store_true",
        default=False,
        help="Enable kline_adjusted_research ex-dividend sensitivity & adjusted evaluation.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    families_arg: list[str] | None = None
    if args.families is not None:
        raw_fams = [part.strip() for part in str(args.families).split(",") if part.strip()]
        if not raw_fams:
            print(
                "Error: --families must contain at least one valid family name. "
                f"Valid families: {', '.join(STRATEGY_LAB_FAMILY_NAMES)}",
                file=sys.stderr,
            )
            return 1
        families_arg = raw_fams

    try:
        report = run_walk_forward_calibration(
            args.database,
            as_of=args.as_of,
            families=families_arg,
            include_screeners=not bool(args.skip_screeners),
            include_candidates=not bool(args.skip_candidates),
            include_market_view=True,
            include_adjusted=bool(args.include_adjusted),
        )
    except (OSError, ValueError, RuntimeError, sqlite3.DatabaseError, SQLAlchemyError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    try:
        out_dir = Path(args.output_dir).expanduser().resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        json_path = out_dir / "calibration_report.json"
        md_path = out_dir / "calibration_report.md"

        sanitized = _sanitize_json(report)
        with json_path.open("w", encoding="utf-8") as fh:
            json.dump(sanitized, fh, ensure_ascii=False, allow_nan=False, indent=2)
            fh.write("\n")

        md_text = render_calibration_markdown(sanitized)
        md_path.write_text(md_text, encoding="utf-8")
    except OSError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    mt = sanitized.get("multiple_testing") or {}
    ba = sanitized.get("before_after") or []
    promoted_fams = sum(1 for item in ba if item.get("promotion_decision") == "promote")
    cands = sanitized.get("candidate_strategies") or []
    promoted_cands = sum(1 for item in cands if item.get("promotion_decision") == "promote")
    print(
        f"Strategy calibration complete: schema={sanitized.get('schema_version')} "
        f"as_of={sanitized.get('as_of')} trials={mt.get('total_trials')} "
        f"families={len(ba)} (promoted={promoted_fams}) "
        f"candidates={len(cands)} (promoted={promoted_cands}) "
        f"db_unchanged={sanitized.get('database_unchanged')} "
        f"json={json_path} md={md_path}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
