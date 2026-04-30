import requests, urllib3
urllib3.disable_warnings()
patterns=[
 't187ap05_L_{ym}','t187ap05_L_{y}_{m}','t187ap05_L_{y}{m}','t187ap05_L_{y}_{mm}',
 't187ap05_O_{ym}','mopsfin_t187ap05_O_{ym}','mopsfin_t187ap05_O_{y}_{m}',
]
# test handful months
months=[('115','03'),('115','02'),('114','12'),('114','03')]
for y,m in months:
  ym=y+m
  for pat in patterns:
    p=pat.format(ym=ym,y=y,m=str(int(m)),mm=m)
    u='https://openapi.twse.com.tw/v1/opendata/'+p if 'O' not in p else 'https://www.tpex.org.tw/openapi/v1/'+p
    try:
      r=requests.get(u,timeout=12,verify=False)
      if r.status_code!=200:
        continue
      try:
        j=r.json()
      except Exception:
        continue
      if isinstance(j,list) and len(j)>0:
        print('HIT',u,'rows',len(j))
    except Exception:
      pass
