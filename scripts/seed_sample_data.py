# scripts/seed_sample_data.py - 範例：載入少量資料供測試
"""Run from project root: python scripts/seed_sample_data.py"""
import sys
from pathlib import Path
from datetime import date, timedelta

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend.database import SessionLocal, engine
from backend.models import Base
from backend.services.data_loader import load_stock_list, load_institutional, load_kline, load_custodian


def main():
    Base.metadata.create_all(bind=engine)
    db = SessionLocal()
    try:
        print("Loading stock list...")
        n = load_stock_list(db)
        print(f"  Loaded {n} stocks.")
        end = date.today()
        start = end - timedelta(days=60)
        print("Loading institutional (all stocks, recent 60d)...")
        n = load_institutional(db, start, end)
        print(f"  Loaded {n} rows.")
        # 少數幾檔 K 線
        for sid in ["2330", "2454", "2317", "2412", "2303"]:
            print(f"Loading K-line {sid}...")
            load_kline(db, sid, start, end)
        print("Loading custodian (latest Friday)...")
        d = end
        while d.weekday() > 4:
            d -= timedelta(days=1)
        n = load_custodian(db, d)
        print(f"  Loaded {n} rows.")
        print("Done. Use GET /api/screen/rising and /api/screen/high-risk.")
    finally:
        db.close()


if __name__ == "__main__":
    main()
