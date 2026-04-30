import sqlite3
import pandas as pd
from datetime import date, timedelta

DB = r"chip_strategy.db"
conn = sqlite3.connect(DB)
conn.row_factory = sqlite3.Row

as_of_row = conn.execute("SELECT MAX(date) d FROM kline_technical").fetchone()
as_of = pd.to_datetime(as_of_row['d']).date()

k_start = as_of - timedelta(days=260)
inst_start = as_of - timedelta(days=40)
min_volume = 1500
breakout_lookback = 100
min_industry_breadth = 0.35

kdf = pd.read_sql_query(
    """
    SELECT stock_id, date, open, high, low, close, volume, ma20, ma20_slope_pct
    FROM kline_technical
    WHERE date BETWEEN ? AND ?
    ORDER BY stock_id, date
    """,
    conn,
    params=[str(k_start), str(as_of)],
)
if kdf.empty:
    print('no kline data')
    raise SystemExit(0)
kdf['stock_id'] = kdf['stock_id'].astype(str)
kdf['date'] = pd.to_datetime(kdf['date'])
for c in ['open','high','low','close','volume','ma20','ma20_slope_pct']:
    kdf[c] = pd.to_numeric(kdf[c], errors='coerce')

meta = pd.read_sql_query("SELECT stock_id,name,industry FROM stock_basic", conn)
meta['stock_id'] = meta['stock_id'].astype(str)

theme = pd.read_sql_query("SELECT stock_id, precise_group FROM stock_theme_cache", conn)
if theme.empty:
    theme = pd.DataFrame(columns=['stock_id','precise_group'])
theme['stock_id'] = theme['stock_id'].astype(str)
theme_map = dict(zip(theme['stock_id'], theme['precise_group'].fillna('').astype(str).str.strip()))

inst = pd.read_sql_query(
    """
    SELECT stock_id, date, buy, sell
    FROM institutional_daily
    WHERE name='Investment_Trust' AND date BETWEEN ? AND ?
    ORDER BY stock_id, date
    """,
    conn,
    params=[str(inst_start), str(as_of)],
)
if not inst.empty:
    inst['stock_id'] = inst['stock_id'].astype(str)
    inst['date'] = pd.to_datetime(inst['date'])
    inst['buy'] = pd.to_numeric(inst['buy'], errors='coerce').fillna(0.0)
    inst['sell'] = pd.to_numeric(inst['sell'], errors='coerce').fillna(0.0)
    inst['net'] = inst['buy'] - inst['sell']

rev = pd.read_sql_query(
    """
    WITH x AS (
      SELECT stock_id, date, yoy_pct,
             ROW_NUMBER() OVER (PARTITION BY stock_id ORDER BY date DESC) rn
      FROM monthly_revenue
      WHERE date <= ?
    )
    SELECT stock_id, date, yoy_pct FROM x WHERE rn=1
    """,
    conn,
    params=[str(as_of)],
)
rev['stock_id'] = rev['stock_id'].astype(str) if not rev.empty else rev
rev_map = {str(r['stock_id']): r['yoy_pct'] for _, r in rev.iterrows()} if not rev.empty else {}

eps = pd.read_sql_query(
    """
    WITH x AS (
      SELECT stock_id, date, eps_basic,
             ROW_NUMBER() OVER (PARTITION BY stock_id ORDER BY date DESC) rn
      FROM quarterly_eps
      WHERE date <= ?
    )
    SELECT stock_id, date, eps_basic FROM x WHERE rn=1
    """,
    conn,
    params=[str(as_of)],
)
eps['stock_id'] = eps['stock_id'].astype(str) if not eps.empty else eps
eps_map = {str(r['stock_id']): r['eps_basic'] for _, r in eps.iterrows()} if not eps.empty else {}

stock_hot = {}
stock_signal = {}
base_universe = 0
for sid, g in kdf.groupby('stock_id'):
    g = g.sort_values('date').tail(170).reset_index(drop=True)
    if len(g) < 80:
        continue
    cur = g.iloc[-1]
    if pd.Timestamp(cur['date']).date() != as_of:
        continue
    base_universe += 1

    close = float(cur['close'])
    vol = float(cur['volume'] or 0)
    ma20 = float(cur['ma20']) if pd.notna(cur['ma20']) else None
    slope = float(cur['ma20_slope_pct']) if pd.notna(cur['ma20_slope_pct']) else 0.0

    base = g.iloc[:-5].tail(breakout_lookback)
    if base.empty:
        continue
    pressure = float(base['high'].max())
    avg20_vol = float(g['volume'].tail(20).mean() or 0.0)
    vol_ratio = (vol/avg20_vol) if avg20_vol > 0 else 0.0
    breakout_recent = float(g['close'].tail(3).max()) >= pressure * 0.98
    breakout_ok = close >= pressure * 0.98 or breakout_recent
    trend_ok = (ma20 is not None) and (close >= ma20 * 0.98) and (slope >= -0.05)
    hot = trend_ok and vol_ratio >= 1.0
    tech_breakout_ok = bool((breakout_ok and vol_ratio >= 0.9) or (trend_ok and vol_ratio >= 1.2))

    stock_hot[sid] = bool(hot)
    stock_signal[sid] = {'volume': int(vol), 'tech_breakout_ok': tech_breakout_ok}

industry_total = {}
industry_hot = {}
sid_group_map = {}
for sid, hot in stock_hot.items():
    precise = str(theme_map.get(sid, '') or '').strip()
    if not precise:
        continue
    sid_group_map[sid] = precise
    industry_total[precise] = industry_total.get(precise, 0) + 1
    if hot:
        industry_hot[precise] = industry_hot.get(precise, 0) + 1

c_volume = c_tech = c_trust = c_group = c_fund = c_all = 0
for sid, sig in stock_signal.items():
    if sig['volume'] < min_volume:
        continue
    c_volume += 1

    if not sig['tech_breakout_ok']:
        continue
    c_tech += 1

    trust_ok = False
    if not inst.empty:
        t = inst[inst['stock_id'] == sid].sort_values('date')
        if not t.empty:
            by_d = t.groupby('date')['net'].sum().tail(12)
            recent3 = by_d.tail(3)
            recent5 = by_d.tail(5)
            prior7 = by_d.iloc[max(0, len(by_d)-10):max(0, len(by_d)-3)]
            trust_recent3 = float(recent3.sum()) if len(recent3) else 0.0
            trust_prior7 = float(prior7.sum()) if len(prior7) else 0.0
            trust_ok = (
                len(recent3) >= 2 and (recent3 > 0).sum() >= 1 and float(recent5.sum()) > 0
                and (trust_prior7 <= 0 or float(recent5.sum()) >= trust_prior7 * 0.2)
            )
    if not trust_ok:
        continue
    c_trust += 1

    precise_group = sid_group_map.get(sid) or str(theme_map.get(sid, '') or '').strip()
    if not precise_group:
        continue
    total_n = industry_total.get(precise_group, 0)
    hot_n = industry_hot.get(precise_group, 0)
    breadth = (hot_n/total_n) if total_n > 0 else 0.0
    industry_ok = total_n >= 3 and breadth >= min_industry_breadth
    if not industry_ok:
        continue
    c_group += 1

    yoy = rev_map.get(sid)
    epsv = eps_map.get(sid)
    fundamental_ok = (yoy is not None and float(yoy) > 0) and (epsv is not None and float(epsv) > 0)
    if not fundamental_ok:
        continue
    c_fund += 1

    c_all += 1

print(f"as_of={as_of}")
print(f"universe={base_universe}")
print(f"pass_volume={c_volume}")
print(f"pass_tech={c_tech}")
print(f"pass_trust={c_trust}")
print(f"pass_group={c_group}")
print(f"pass_fundamental={c_fund}")
print(f"final_pass={c_all}")

# data coverage
rev_cov = len(rev_map)
eps_cov = len(eps_map)
pg_cov = sum(1 for v in theme_map.values() if str(v or '').strip())
print(f"coverage_revenue={rev_cov}")
print(f"coverage_eps={eps_cov}")
print(f"coverage_precise_group={pg_cov}")


