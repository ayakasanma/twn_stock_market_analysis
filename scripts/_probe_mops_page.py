import requests, urllib3, re
urllib3.disable_warnings()
url='https://mops.twse.com.tw/mops/web/t05st10_ifrs'
r=requests.get(url,timeout=40,verify=False)
print('status',r.status_code,'len',len(r.text))
print('has_ajax', 'ajax_t05st10_ifrs' in r.text)
for m in re.findall(r'action="([^"]+)"', r.text)[:20]:
    print('action',m)
print('title snippet', re.sub(r'\s+',' ',r.text[:300]))
