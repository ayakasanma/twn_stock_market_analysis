"""補齊 K 線缺口：2025-07-08 ~ 2026-02-01"""
from datetime import date

from backend.database import SessionLocal
from backend.services.public_data_loader import load_twse_public_data


def main() -> None:
    db = SessionLocal()
    try:
        result = load_twse_public_data(
            db,
            start=date(2025, 7, 8),
            end=date(2026, 2, 1),
            max_workers=6,
        )
        print("FILL DONE:", result)
    finally:
        db.close()


if __name__ == "__main__":
    main()
