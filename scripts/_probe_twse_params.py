import requests, urllib3
urllib3.disable_warnings()
base='https://openapi.twse.com.tw/v1/opendata/t187ap05_L'
params_list=[{}, {'date':'20250301'}, {'date':'20250331'}, {'yy':'115','mm':'03'}, {'year':'115','month':'03'}, {'資料年月':'11503'}]
for p in params_list:
    try:
        r=requests.get(base,params=p,timeout=45,verify=False)
        arr=r.json()
        ym=''
        if isinstance(arr,list) and arr:
            k='資料年月'
            if k in arr[0]:
                ym=str(arr[0][k])
        print('params',p,'status',r.status_code,'rows',len(arr) if isinstance(arr,list) else 'na','ym',ym)
    except Exception as e:
        print('params',p,'err',e)
