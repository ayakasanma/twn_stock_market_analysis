from backend.database import SessionLocal
from sqlalchemy import text

db = SessionLocal()
r = db.execute(text("SELECT COUNT(*), MIN(date), MAX(date) FROM kline_technical WHERE date < '2026-02-01'")).fetchone()
print("older:", r)
r2 = db.execute(text("SELECT COUNT(DISTINCT date), MIN(date), MAX(date), COUNT(*) FROM kline_technical")).fetchone()
print("all(dates, min, max, rows):", r2)
db.close()
