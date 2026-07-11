import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sqlalchemy import text
from backend.database import SessionLocal

db = SessionLocal()
try:
    target = '2026-02-16'
    before = db.execute(text('SELECT COUNT(*) FROM kline_technical WHERE date=:d'), {'d': target}).scalar() or 0
    db.execute(text('DELETE FROM kline_technical WHERE date=:d'), {'d': target})
    db.commit()
    after = db.execute(text('SELECT COUNT(*) FROM kline_technical WHERE date=:d'), {'d': target}).scalar() or 0
    print(f'date={target} deleted={before-after} before={before} after={after}')
finally:
    db.close()
