import requests, urllib3
urllib3.disable_warnings()
urls=['https://www.tpex.org.tw/openapi/v1/swagger.json','https://www.tpex.org.tw/openapi/swagger.json','https://www.tpex.org.tw/openapi/']
for u in urls:
  try:
    r=requests.get(u,timeout=40,verify=False)
    print(u,'status',r.status_code,'len',len(r.text), 'ctype', r.headers.get('content-type'))
    print(r.text[:120].replace('\n',' '))
  except Exception as e:
    print(u,'err',e)
