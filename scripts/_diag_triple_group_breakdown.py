import sqlite3, pandas as pd
from datetime import timedelta
conn=sqlite3.connect('chip_strategy.db')
as_of=pd.to_datetime(conn.execute("select max(date) from kline_technical").fetchone()[0]).date()
ks=as_of-timedelta(days=260); isd=as_of-timedelta(days=40)
k=pd.read_sql_query("select stock_id,date,high,close,volume,ma20,ma20_slope_pct from kline_technical where date between ? and ? order by stock_id,date",conn,params=[str(ks),str(as_of)])
k['stock_id']=k['stock_id'].astype(str); k['date']=pd.to_datetime(k['date'])
for c in ['high','close','volume','ma20','ma20_slope_pct']: k[c]=pd.to_numeric(k[c],errors='coerce')
theme=pd.read_sql_query("select stock_id,precise_group from stock_theme_cache",conn); theme['stock_id']=theme['stock_id'].astype(str); tmap=dict(zip(theme['stock_id'], theme['precise_group'].fillna('').astype(str).str.strip()))
inst=pd.read_sql_query("select stock_id,date,buy,sell from institutional_daily where name='Investment_Trust' and date between ? and ? order by stock_id,date",conn,params=[str(isd),str(as_of)])
inst['stock_id']=inst['stock_id'].astype(str); inst['date']=pd.to_datetime(inst['date']); inst['net']=pd.to_numeric(inst['buy'],errors='coerce').fillna(0)-pd.to_numeric(inst['sell'],errors='coerce').fillna(0)
stock_hot={}; pass_tt=[]
for sid,g in k.groupby('stock_id'):
 g=g.sort_values('date').tail(170).reset_index(drop=True)
 if len(g)<80 or pd.Timestamp(g.iloc[-1]['date']).date()!=as_of: continue
 cur=g.iloc[-1]; close=float(cur['close']); vol=float(cur['volume'] or 0); ma20=float(cur['ma20']) if pd.notna(cur['ma20']) else None; slope=float(cur['ma20_slope_pct']) if pd.notna(cur['ma20_slope_pct']) else 0
 base=g.iloc[:-5].tail(100)
 if base.empty: continue
 pressure=float(base['high'].max()); avg=float(g['volume'].tail(20).mean() or 0); vr=(vol/avg if avg>0 else 0)
 bo=(close>=pressure*0.98) or (float(g['close'].tail(3).max())>=pressure*0.98); tr=(ma20 is not None) and (close>=ma20*0.98) and (slope>=-0.05)
 stock_hot[sid]=bool(tr and vr>=1.0)
 tech=((bo and vr>=0.9) or (tr and vr>=1.2))
 if vol<1500 or not tech: continue
 t=inst[inst['stock_id']==sid].sort_values('date')
 trust=False
 if not t.empty:
  by=t.groupby('date')['net'].sum().tail(12); r3=by.tail(3); r5=by.tail(5); p7=by.iloc[max(0,len(by)-10):max(0,len(by)-3)]
  pr7=float(p7.sum()) if len(p7) else 0
  trust=(len(r3)>=2 and (r3>0).sum()>=1 and float(r5.sum())>0 and (pr7<=0 or float(r5.sum())>=pr7*0.2))
 if trust: pass_tt.append(sid)

ind_total={}; ind_hot={}
for sid,hot in stock_hot.items():
 pg=tmap.get(sid,'').strip();
 if not pg: continue
 ind_total[pg]=ind_total.get(pg,0)+1
 if hot: ind_hot[pg]=ind_hot.get(pg,0)+1

rows=[]
for sid in pass_tt:
 pg=tmap.get(sid,'').strip(); total=ind_total.get(pg,0); hot=ind_hot.get(pg,0); breadth=(hot/total if total else 0)
 rows.append((sid,pg,total,breadth,total>=3,breadth>=0.35,(total>=3 and breadth>=0.35)))

df=pd.DataFrame(rows, columns=['sid','pg','total','breadth','total_ge3','breadth_ge035','group_ok'])
print('after_tech_trust',len(df))
print('group_ok',int(df['group_ok'].sum()))
print('fail_total_lt3',int((~df['total_ge3']).sum()))
print('fail_breadth_lt035',int((df['total_ge3'] & ~df['breadth_ge035']).sum()))
print('top_fail_groups')
print(df[~df['group_ok']].groupby('pg').size().sort_values(ascending=False).head(10).to_string())
