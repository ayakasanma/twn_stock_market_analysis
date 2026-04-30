import requests, urllib3, re
urllib3.disable_warnings()
s=requests.Session()
headers={'User-Agent':'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36'}
for u in ['https://mops.twse.com.tw/mops/web/index','https://mops.twse.com.tw/mops/web/t05st10_ifrs']:
    r=s.get(u,headers=headers,timeout=40,verify=False)
    print('GET',u,'status',r.status_code,'len',len(r.text),'cookies',s.cookies.get_dict())

post_url='https://mops.twse.com.tw/mops/web/ajax_t05st10_ifrs'
payload={'encodeURIComponent':'1','step':'1','firstin':'1','off':'1','queryName':'co_id','inpuType':'co_id','TYPEK':'sii','year':'115','month':'3'}
headers2=headers|{'Referer':'https://mops.twse.com.tw/mops/web/t05st10_ifrs','Origin':'https://mops.twse.com.tw'}
r=s.post(post_url,data=payload,headers=headers2,timeout=40,verify=False)
print('POST status',r.status_code,'len',len(r.text))
print(re.sub(r'\s+',' ',r.text[:250]))
