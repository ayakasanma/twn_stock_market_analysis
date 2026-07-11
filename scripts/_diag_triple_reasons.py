import sqlite3
import pandas as pd
from datetime import timedelta

conn = sqlite3.connect('chip_strategy.db')
conn.row_factory = sqlite3.Row
as_of = pd.to_datetime(conn.execute("SELECT MAX(date) d FROM kline_technical").fetchone()['d']).date()

k_start = as_of - timedelta(days=260)
inst_start = as_of - timedelta(days=40)
min_volume = 1500
breakout_lookback = 100
min_industry_breadth = 0.35

kdf = pd.read_sql_query("SELECT stock_id, date, high, close, volume, ma20, ma20_slope_pct FROM kline_technical WHERE date BETWEEN ? AND ? ORDER BY stock_id, date", conn, params=[str(k_start), str(as_of)])
kdf['stock_id']=kdf['stock_id'].astype(str); kdf['date']=pd.to_datetime(kdf['date'])
for c in ['high','close','volume','ma20','ma20_slope_pct']:
    kdf[c]=pd.to_numeric(kdf[c], errors='coerce')

theme = pd.read_sql_query("SELECT stock_id, precise_group FROM stock_theme_cache", conn)
theme['stock_id']=theme['stock_id'].astype(str)
theme_map = dict(zip(theme['stock_id'], theme['precise_group'].fillna('').astype(str).str.strip()))

inst = pd.read_sql_query("SELECT stock_id, date, buy, sell FROM institutional_daily WHERE name='Investment_Trust' AND date BETWEEN ? AND ? ORDER BY stock_id, date", conn, params=[str(inst_start), str(as_of)])
if not inst.empty:
    inst['stock_id']=inst['stock_id'].astype(str); inst['date']=pd.to_datetime(inst['date'])
    inst['buy']=pd.to_numeric(inst['buy'], errors='coerce').fillna(0.0)
    inst['sell']=pd.to_numeric(inst['sell'], errors='coerce').fillna(0.0)
    inst['net']=inst['buy']-inst['sell']

rev = pd.read_sql_query("WITH x AS (SELECT stock_id,date,yoy_pct, ROW_NUMBER() OVER (PARTITION BY stock_id ORDER BY date DESC) rn FROM monthly_revenue WHERE date<=?) SELECT stock_id,yoy_pct FROM x WHERE rn=1", conn, params=[str(as_of)])
rev_map={str(r['stock_id']): (float(r['yoy_pct']) if r['yoy_pct'] is not None else None) for _,r in rev.iterrows()} if not rev.empty else {}

eps = pd.read_sql_query("WITH x AS (SELECT stock_id,date,eps_basic, ROW_NUMBER() OVER (PARTITION BY stock_id ORDER BY date DESC) rn FROM quarterly_eps WHERE date<=?) SELECT stock_id,eps_basic FROM x WHERE rn=1", conn, params=[str(as_of)])
eps_map={str(r['stock_id']): (float(r['eps_basic']) if r['eps_basic'] is not None else None) for _,r in eps.iterrows()} if not eps.empty else {}

stock_hot={}; stock_signal={}
for sid,g in kdf.groupby('stock_id'):
    g=g.sort_values('date').tail(170).reset_index(drop=True)
    if len(g)<80: continue
    cur=g.iloc[-1]
    if pd.Timestamp(cur['date']).date()!=as_of: continue
    close=float(cur['close']); vol=float(cur['volume'] or 0)
    ma20=float(cur['ma20']) if pd.notna(cur['ma20']) else None
    slope=float(cur['ma20_slope_pct']) if pd.notna(cur['ma20_slope_pct']) else 0.0
    base=g.iloc[:-5].tail(breakout_lookback)
    if base.empty: continue
    pressure=float(base['high'].max())
    avg20=float(g['volume'].tail(20).mean() or 0.0)
    vr=(vol/avg20) if avg20>0 else 0.0
    bo=(close>=pressure*0.98) or (float(g['close'].tail(3).max())>=pressure*0.98)
    tr=(ma20 is not None) and (close>=ma20*0.98) and (slope>=-0.05)
    stock_hot[sid]=bool(tr and vr>=1.0)
    stock_signal[sid]={'volume':int(vol),'tech':bool((bo and vr>=0.9) or (tr and vr>=1.2))}

industry_total={}; industry_hot={}; sid_group={}
for sid,hot in stock_hot.items():
    pg=str(theme_map.get(sid,'') or '').strip()
    if not pg: continue
    sid_group[sid]=pg
    industry_total[pg]=industry_total.get(pg,0)+1
    if hot: industry_hot[pg]=industry_hot.get(pg,0)+1

rows=[]
for sid,sig in stock_signal.items():
    if sig['volume']<min_volume or not sig['tech']: continue
    trust=False
    t=inst[inst['stock_id']==sid].sort_values('date') if not inst.empty else pd.DataFrame()
    if not t.empty:
        by=t.groupby('date')['net'].sum().tail(12)
        r3=by.tail(3); r5=by.tail(5); p7=by.iloc[max(0,len(by)-10):max(0,len(by)-3)]
        pr7=float(p7.sum()) if len(p7) else 0.0
        trust=(len(r3)>=2 and (r3>0).sum()>=1 and float(r5.sum())>0 and (pr7<=0 or float(r5.sum())>=pr7*0.2))
    if not trust: continue
    pg=sid_group.get(sid,'')
    total=industry_total.get(pg,0); hot=industry_hot.get(pg,0); breadth=(hot/total if total else 0.0)
    group_ok=(total>=3 and breadth>=min_industry_breadth)
    yoy=rev_map.get(sid); epsv=eps_map.get(sid)
    rows.append((sid,pg,total,breadth,group_ok,yoy,epsv))

cands=pd.DataFrame(rows, columns=['sid','pg','total','breadth','group_ok','yoy','eps'])
print('candidates_after_tech_trust=',len(cands))
if cands.empty:
    raise SystemExit(0)
print('group_ok=',int(cands['group_ok'].sum()))
if cands['group_ok'].any():
    g=cands[cands['group_ok']].copy()
    print('group_ok_count=',len(g))
    print('missing_yoy=',int(g['yoy'].isna().sum()))
    print('yoy_le_0=',int((g['yoy'].fillna(-999)<=0).sum()))
    print('missing_eps=',int(g['eps'].isna().sum()))
    print('eps_le_0=',int((g['eps'].fillna(-999)<=0).sum()))
    g['fund_ok']=g['yoy'].notna() & (g['yoy']>0) & g['eps'].notna() & (g['eps']>0)
    print('fund_ok=',int(g['fund_ok'].sum()))
    print('sample_group_ok_top=')
    print(g.sort_values(['breadth','total'], ascending=[False,False]).head(10).to_string(index=False))
