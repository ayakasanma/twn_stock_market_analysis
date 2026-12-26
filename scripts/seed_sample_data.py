# scripts/seed_sample_data.py - 範例：載入少量公開資料供本機開發與 smoke 測試
"""Run from project root: python scripts/seed_sample_data.py"""
import sys
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend.database import SessionLocal, init_database_schema
from backend.services.public_data_loader import load_custodian_tdcc, load_twse_public_data
from backend.services.scheduled_refresh import taipei_today
from backend.services.sinotrade_market_loader import load_sinotrade_kline, load_stock_list_free

SAMPLE_STOCK_IDS = ["2330", "2454", "2317", "2412", "8358"]


def main():
    init_database_schema()
    db = SessionLocal()
    try:
        print("Loading official TWSE/TPEx stock list...")
        stock_res = load_stock_list_free(db)
        print(f"  Stock list result: {stock_res}")

        end = taipei_today()
        start = end - timedelta(days=7)
        print(f"Loading recent TWSE/TPEx public OHLCV + institutional ({start}..{end})...")
        market_res = load_twse_public_data(db, start, end, max_workers=4)
        print(f"  Market result: {market_res}")

        print(f"Loading 1-year daily K-lines for sample stocks: {', '.join(SAMPLE_STOCK_IDS)}...")
        kline_res = load_sinotrade_kline(
            db,
            SAMPLE_STOCK_IDS,
            bars=260,
            max_workers=4,
            recompute_indicators=True,
        )
        print(f"  Sample K-line result: {kline_res}")

        print("Loading latest TDCC custodian snapshot (optional)...")
        try:
            tdcc_res = load_custodian_tdcc(db)
            print(f"  TDCC result: {tdcc_res}")
        except Exception as exc:
            db.rollback()
            print(f"  TDCC skipped (upstream unavailable): {type(exc).__name__}")

        print("Done. Use GET /api/screen/rising and /api/screen/high-risk.")
    finally:
        db.close()


if __name__ == "__main__":
    main()
