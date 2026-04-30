import requests, urllib3, re
urllib3.disable_warnings()

from backend.services.public_data_loader import _tdcc_query_one, _tdcc_parse_stock_table
import sys

for sid, dt in [("2454", "20260417"), ("2454", "20260410"), ("1101", "20260327"), ("2317", "20260410")]:
    r = _tdcc_query_one(sid, dt)
    print(sid, dt, "-> rows=", len(r))
    if len(r) < 5:
        # directly reproduce and dump
        h = {
            "User-Agent": "Mozilla/5.0",
            "Referer": "https://www.tdcc.com.tw/portal/zh/smWeb/qryStock",
        }
        s = requests.Session()
        r0 = s.get("https://www.tdcc.com.tw/portal/zh/smWeb/qryStock", headers=h, timeout=20, verify=False)
        token = re.search(r'name="SYNCHRONIZER_TOKEN"[^>]*value="([^"]*)"', r0.text).group(1)
        data = {
            "SYNCHRONIZER_TOKEN": token,
            "SYNCHRONIZER_URI": "/portal/zh/smWeb/qryStock",
            "method": "submit",
            "firDate": dt,
            "scaDate": dt,
            "sqlMethod": "StockNo",
            "stockNo": sid,
            "stockName": "",
            "StockNo": sid,
            "radioStockNo": "StockNo",
            "REQ_OPR": "SELECT",
        }
        rr = s.post("https://www.tdcc.com.tw/portal/zh/smWeb/qryStock", data=data, headers={**h, "Origin": "https://www.tdcc.com.tw"}, timeout=30, verify=False)
        print("  status=", rr.status_code, "len=", len(rr.text), "1-999@", rr.text.find("1-999"), "查無@", rr.text.find("查無資料"), "超過@", rr.text.find("超過"))
        # Print a snippet around 1-999 if present
        idx = rr.text.find("1-999")
        if idx > 0:
            print("  snippet rows parsed:", len(_tdcc_parse_stock_table(rr.text)))
