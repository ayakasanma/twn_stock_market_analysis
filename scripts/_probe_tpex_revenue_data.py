import requests, urllib3
urllib3.disable_warnings()
for p in ['mopsfin_t187ap05_O','t187ap05_R','mopsfin_t187ap05_OA']:
  u='https://www.tpex.org.tw/openapi/v1/'+p
  arr=requests.get(u,timeout=60,verify=False).json()
  print(p,'rows',len(arr) if isinstance(arr,list) else 'na')
  if isinstance(arr,list) and arr:
    keys=list(arr[0].keys())
    print(' keys',keys[:6])
    ym=[k for k in keys if '年月' in k or '年' in k and '月' in k]
    if ym:
      k=ym[0]
      vals={str(x.get(k,'')) for x in arr}
      print(' ym_col',k,'uniq',len(vals),'sample',sorted(list(vals))[:3])
