import requests
u='https://openapi.twse.com.tw/v1/opendata/t187ap05_L'
r=requests.get(u,timeout=120,verify=False).json()
print('rows',len(r))
if not r:
  raise SystemExit
keys=list(r[0].keys())
print('keys',keys)
# find probable yearmonth columns by value pattern
cand=[]
for k in keys:
  vals=[str(x.get(k,'')) for x in r[:200] if x.get(k) is not None]
  if not vals: continue
  if sum(v.isdigit() and len(v)==5 for v in vals)>=50:
    cand.append(k)
print('ym_candidates',cand)
for k in cand:
  uniq=len(set(str(x.get(k,'')) for x in r))
  sample=sorted(set(str(x.get(k,'')) for x in r))[:5]
  print('col',k,'unique',uniq,'sample',sample)
