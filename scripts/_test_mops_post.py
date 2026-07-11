import requests
url='https://mops.twse.com.tw/mops/web/ajax_t05st10_ifrs'
for typek in ['sii','otc']:
  data={'encodeURIComponent':'1','step':'1','firstin':'1','off':'1','queryName':'co_id','inpuType':'co_id','TYPEK':typek,'year':'115','month':'3'}
  r=requests.post(url,data=data,timeout=30,verify=False)
  print(typek,r.status_code,len(r.text),r.text[:120])
