from backend.database import SessionLocal
from sqlalchemy import text

db = SessionLocal()
r = db.execute(
    text(
        "SELECT date, COUNT(DISTINCT stock_id) FROM custodian_shareholders "
        "WHERE holding_shares_level='17' GROUP BY date ORDER BY date DESC"
    )
).fetchall()
print("按週的股票數覆蓋：")
for row in r:
    print(" ", row)

total = db.execute(
    text(
        "SELECT COUNT(DISTINCT stock_id) FROM custodian_shareholders "
        "WHERE holding_shares_level='17' "
        "AND stock_id IN (SELECT stock_id FROM custodian_shareholders WHERE date <> (SELECT MIN(date) FROM custodian_shareholders))"
    )
).fetchone()
print("\n有多週資料的股票數（可算變化）：", total)

db.close()
