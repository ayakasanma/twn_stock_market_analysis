from backend.database import SessionLocal
from sqlalchemy import text

db = SessionLocal()
print("latest kline date:", db.execute(text("SELECT MAX(date) FROM kline_technical")).fetchone())
print("latest inst  date:", db.execute(text("SELECT MAX(date) FROM institutional_daily")).fetchone())
print("custodian dates:", db.execute(text("SELECT DISTINCT date FROM custodian_shareholders ORDER BY date DESC LIMIT 10")).fetchall())
print("rising-prep count: stocks with kline on latest date:", db.execute(text("SELECT COUNT(DISTINCT stock_id) FROM kline_technical WHERE date=(SELECT MAX(date) FROM kline_technical)")).fetchone())
print("institutional count on latest: ", db.execute(text("SELECT COUNT(DISTINCT stock_id) FROM institutional_daily WHERE date=(SELECT MAX(date) FROM institutional_daily)")).fetchone())

# try sampling one stock's main_10 etc.
rows = db.execute(text("""
  SELECT stock_id, SUM(buy)-SUM(sell) AS net
  FROM institutional_daily
  WHERE date >= (SELECT MAX(date) FROM institutional_daily, (SELECT 1 AS x)) AND date >= (SELECT date(MAX(date), '-14 days') FROM institutional_daily)
  GROUP BY stock_id ORDER BY net DESC LIMIT 5
""")).fetchall()
print("top 5 net buyers last ~10d:", rows)

db.close()
