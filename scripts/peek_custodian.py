from backend.database import SessionLocal
from sqlalchemy import text

db = SessionLocal()
print("=== 2330 各週總戶數 (level=17) ===")
rows = db.execute(
    text(
        "SELECT date, people FROM custodian_shareholders "
        "WHERE stock_id='2330' AND holding_shares_level='17' ORDER BY date DESC"
    )
).fetchall()
for r in rows:
    print(r)

print("\n=== 各 stock 可用週數 ===")
rows = db.execute(
    text(
        "SELECT stock_id, COUNT(DISTINCT date) AS n FROM custodian_shareholders "
        "WHERE holding_shares_level='17' GROUP BY stock_id ORDER BY n DESC LIMIT 10"
    )
).fetchall()
for r in rows:
    print(r)

db.close()
