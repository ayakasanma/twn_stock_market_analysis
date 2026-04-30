import requests, urllib3
urllib3.disable_warnings()
for p in ['t187ap46_L_1','t187ap46_L_7','t187ap46_L_21','t187ap05_P','t187ap05_L']:
  u=f'https://openapi.twse.com.tw/v1/opendata/{p}'
  try:
    r=requests.get(u,timeout=60,verify=False)
    arr=r.json()
    print(p,'rows',len(arr))
    if arr:
      keys=list(arr[0].keys())
      ym=[k for k in keys if '年月' in k]
      if ym:
        k=ym[0]
        vals={str(x.get(k,'')) for x in arr}
        print(' ym_col',k,'uniq',len(vals),'sample',sorted(list(vals))[:3])
      else:
        print(' no年月')
  except Exception as e:
    print(p,'err',e)
