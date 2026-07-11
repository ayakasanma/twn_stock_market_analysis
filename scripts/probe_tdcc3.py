from backend.services.public_data_loader import _tdcc_query_one

rows = _tdcc_query_one("2317", "20260410")
print("2317 20260410 rows:")
for r in rows:
    print(" ", r)
print("levels:", sorted(int(r["level"]) for r in rows))
