import requests, urllib3
urllib3.disable_warnings()
for u in ['https://openapi.twse.com.tw/v1/opendata/t187ap05_L','https://openapi.twse.com.tw/v1/opendata/t187ap05_P']:
  try:
    arr=requests.get(u,timeout=45,verify=False).json()
    print(u, type(arr), len(arr) if isinstance(arr,list) else 'na')
    if isinstance(arr,list) and arr:
      print(list(arr[0].keys())[:5])
  except Exception as e:
    print('ERR',u,e)
