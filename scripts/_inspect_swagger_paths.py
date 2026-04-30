import requests, json
j=requests.get('https://openapi.twse.com.tw/v1/swagger.json',timeout=120).json()
for p in ['/opendata/t187ap05_L','/opendata/t187ap46_L_1','/opendata/t187ap46_L_7','/opendata/t187ap45_L','/opendata/t187ap05_P']:
    x=j['paths'].get(p,{})
    g=x.get('get',{})
    print('PATH',p)
    print('summary',g.get('summary'))
    print('params',g.get('parameters'))
    print('---')
