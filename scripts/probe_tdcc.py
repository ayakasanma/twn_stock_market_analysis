import requests, urllib3, re
urllib3.disable_warnings()

H = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0) AppleWebKit/537.36 Chrome/124 Safari/537.36",
    "Accept-Language": "zh-TW,zh;q=0.9",
    "Referer": "https://www.tdcc.com.tw/portal/zh/smWeb/qryStock",
    "Origin": "https://www.tdcc.com.tw",
}

sess = requests.Session()
r0 = sess.get("https://www.tdcc.com.tw/portal/zh/smWeb/qryStock", headers=H, timeout=20, verify=False)

# extract hidden synchronizer
def getv(name):
    m = re.search(rf'<input[^>]*name="{name}"[^>]*value="([^"]*)"', r0.text)
    return m.group(1) if m else ""

token = getv("SYNCHRONIZER_TOKEN")
uri = getv("SYNCHRONIZER_URI")
print("TOKEN=", token, "URI=", uri)

scaDate = "20260417"
data = {
    "SYNCHRONIZER_TOKEN": token,
    "SYNCHRONIZER_URI": uri,
    "method": "submit",
    "firDate": scaDate,
    "scaDate": scaDate,
    "sqlMethod": "StockNo",
    "stockNo": "2330",
    "stockName": "",
    "StockNo": "2330",
    "radioStockNo": "StockNo",
    "REQ_OPR": "SELECT",
}
r = sess.post(
    "https://www.tdcc.com.tw/portal/zh/smWeb/qryStock",
    data=data,
    headers=H,
    timeout=30,
    verify=False,
)
print("POST status=", r.status_code, "len=", len(r.text))
# find 持股分級 table
for needle in ["1-999", "1,000-5,000", "持股分級", "合計", "資料日期", "查無資料"]:
    print(needle, "->", r.text.find(needle))

# try printing region around 1,000-5,000 (actual level string)
idx = r.text.find("1,000-5,000")
if idx > 0:
    print(r.text[max(0, idx-800):idx+2500])
else:
    # maybe it's "1-999" or different style; look for 分級 tbody
    idx2 = r.text.find("分級")
    if idx2 > 0:
        print("snippet @分級:", r.text[max(0,idx2-200):idx2+2500])
