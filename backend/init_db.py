# backend/init_db.py - Create tables
import sys
from pathlib import Path

# Run from project root: python -m backend.init_db
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.database import engine, Base
from backend.models import (
    StockBasic,
    InstitutionalDaily,
    CustodianShareholders,
    KLineTechnical,
    DailyChip,
    BranchPointNature,
    AlertLog,
)
from backend.services.db_migrations import run_migrations
from backend.services.financial_loader import ensure_financial_tables
from backend.database import SessionLocal

def init_db():
    Base.metadata.create_all(bind=engine)
    run_migrations(engine)
    db = SessionLocal()
    try:
        ensure_financial_tables(db)
    finally:
        db.close()
    print("Tables created.")

if __name__ == "__main__":
    init_db()
