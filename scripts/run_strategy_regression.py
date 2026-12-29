#!/usr/bin/env python3
"""Read-only CLI for running multi-strategy historical regression analysis.

Writes <output-dir>/regression_report.json ("strategy-regression-v1", strict
allow_nan=False) and <output-dir>/regression_report.md without mutating the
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

from backend.services.strategy_regression import (  # noqa: E402
    CANONICAL_STRATEGY_IDS,
    _sanitize_json,
    render_regression_markdown,
    run_full_strategy_regression,
)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Run strictly read-only point-in-time historical regression across "
            "stock-selection strategies and write JSON + Markdown reports."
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
        help="Directory where regression_report.json and regression_report.md will be written.",
    )
    parser.add_argument(
        "--as-of",
        default=None,
        help="Point-in-time cutoff date (YYYY-MM-DD). Defaults to latest valid kline date.",
    )
    parser.add_argument(
        "--start-date",
        default=None,
        help="Evaluation window start date (YYYY-MM-DD, inclusive).",
    )
    parser.add_argument(
        "--end-date",
        default=None,
        help="Evaluation window end date (YYYY-MM-DD, inclusive).",
    )
    parser.add_argument(
        "--strategies",
        default=None,
        help=(
            "Optional comma-separated subset of canonical strategy IDs. "
            f"Valid IDs: {', '.join(CANONICAL_STRATEGY_IDS)}"
        ),
    )
    parser.add_argument(
        "--min-stock-count",
        type=int,
        default=0,
        help="Fail non-zero if 4-digit market stock count is below this threshold (default: 0).",
    )
    parser.add_argument(
        "--include-adjusted",
        action="store_true",
        default=False,
        help="Use kline_adjusted_research for ex-dividend/split return sensitivity when available.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    strategies_arg: list[str] | None = None
    if args.strategies is not None:
        raw_strats = [part.strip() for part in str(args.strategies).split(",") if part.strip()]
        if not raw_strats:
            print(
                "Error: --strategies must contain at least one canonical strategy ID. "
                f"Valid IDs: {', '.join(CANONICAL_STRATEGY_IDS)}",
                file=sys.stderr,
            )
            return 1
        strategies_arg = raw_strats

    try:
        report = run_full_strategy_regression(
            args.database,
            as_of=args.as_of,
            start_date=args.start_date,
            end_date=args.end_date,
            strategies=strategies_arg,
            min_stock_count=args.min_stock_count,
            include_adjusted=args.include_adjusted,
        )
    except (OSError, ValueError, RuntimeError, sqlite3.DatabaseError, SQLAlchemyError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    try:
        out_dir = Path(args.output_dir).expanduser().resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        json_path = out_dir / "regression_report.json"
        md_path = out_dir / "regression_report.md"

        sanitized = _sanitize_json(report)
        with json_path.open("w", encoding="utf-8") as fh:
            json.dump(sanitized, fh, ensure_ascii=False, allow_nan=False, indent=2)
            fh.write("\n")

        md_text = render_regression_markdown(sanitized)
        md_path.write_text(md_text, encoding="utf-8")
    except OSError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    n_strats = len(sanitized.get("strategies") or {})
    ready_cnt = sum(
        1 for s in (sanitized.get("strategies") or {}).values() if s.get("status") == "ready"
    )
    print(
        f"Strategy regression complete: schema={sanitized.get('schema_version')} "
        f"as_of={sanitized.get('as_of')} strategies={n_strats} ready={ready_cnt} "
        f"db_unchanged={sanitized.get('database_unchanged')} "
        f"json={json_path} md={md_path}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
