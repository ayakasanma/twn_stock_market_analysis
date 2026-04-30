"""用 Yahoo Finance 一次抓所有股票的 2 年日線。
先清除缺口段 (2025-07-10 ~ 2026-02-01) 的原有資料避免混淆，但保留法人資料。
"""
from datetime import date

from sqlalchemy import text

from backend.database import SessionLocal
from backend.services.public_data_loader import load_yahoo_kline


def main() -> None:
    db = SessionLocal()
    try:
        rows = db.execute(text("SELECT stock_id FROM stock_basic ORDER BY stock_id")).fetchall()
        ids = [str(r[0]) for r in rows if r[0]]
        print(f"target stocks: {len(ids)}")
        result = load_yahoo_kline(
            db,
            ids,
            start=date(2024, 1, 1),
            end=date(2026, 4, 22),
            max_workers=12,
            batch_commit=80,
        )
        print("DONE:", result)
    finally:
        db.close()


if __name__ == "__main__":
    main()
