from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.database import SessionLocal, init_database_schema
from backend.services.refresh_pipeline import run_refresh_pipeline


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the scheduled market-data refresh pipeline.")
    parser.add_argument("--mode", choices=["daily", "full", "bootstrap", "warm"], default="daily")
    args = parser.parse_args()

    init_database_schema()
    db = SessionLocal()
    try:
        result = run_refresh_pipeline(
            db,
            mode=args.mode,
            progress_cb=lambda message, pct: print(f"[{pct:3d}%] {message}", flush=True),
        )
    finally:
        db.close()

    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
