import requests, urllib3
urllib3.disable_warnings()
for i in range(1,22):
  p=f't187ap46_L_{i}'
  u=f'https://openapi.twse.com.tw/v1/opendata/{p}'
  try:
    arr=requests.get(u,timeout=30,verify=False).json()
    n=len(arr) if isinstance(arr,list) else -1
    if n<=0:
      print(p,'rows',n)
      continue
    keys=list(arr[0].keys())
    ym_cols=[k for k in keys if '年月' in k or '年/月' in k]
    ym_info=''
    if ym_cols:
      k=ym_cols[0]
      vals={str(x.get(k,'')) for x in arr}
      ym_info=f' {k} uniq={len(vals)} sample={sorted(list(vals))[:3]}'
    print(p,'rows',n,'keys',keys[:6],ym_info)
  except Exception as e:
    print(p,'err',e)
