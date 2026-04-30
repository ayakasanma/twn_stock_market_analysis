import requests, json, urllib3
urllib3.disable_warnings()
j=requests.get('https://www.tpex.org.tw/openapi/swagger.json',timeout=60,verify=False).json()
for p,v in j.get('paths',{}).items():
  g=v.get('get',{})
  s=(g.get('summary') or '')
  if '營收' in s or '營業收入' in s:
    params=[x.get('name') for x in (g.get('parameters') or [])]
    print('path',p,'summary',s,'params',params)
