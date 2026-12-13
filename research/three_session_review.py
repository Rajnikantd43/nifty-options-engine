"""Exposed three-session descriptive study; no strategy fitting or OOS."""
import csv,json,hashlib,statistics as st
from pathlib import Path
from datetime import datetime,timedelta,time
from collections import Counter
ROOT=Path(__file__).resolve().parents[1]
OUT=ROOT/'data/research/three_session_review'
DAYS=['2026-10-08','2026-10-09','2026-10-12']
FEATURES=['oi_asymmetry','pcr_oi','vix_change_percent','distance_from_vwap_atr','atm_iv','atm_straddle','futures_basis','futures_oi_change','futures_volume','prior15']
def read(p):
 with p.open(encoding='utf-8-sig',newline='') as f:return list(csv.DictReader(f))
def num(x):
 try:return float(x)
 except (TypeError,ValueError):return None
def sign(x):return (x>0)-(x<0)
def ranks(xs):
 s=sorted(xs);return [sum(i+1 for i,v in enumerate(s) if v==x)/s.count(x) for x in xs]
def corr(pairs):
 pairs=[(x,y) for x,y in pairs if x is not None and y is not None]
 if len(pairs)<8:return None
 x,y=zip(*pairs)
 return round(st.correlation(ranks(x),ranks(y)),3) if len(set(x))>1 and len(set(y))>1 else None
def path_stats(spot,atr,bars,d):
 touch='NEITHER'
 for b in bars:
  up=b['high']>=spot+atr;down=b['low']<=spot-atr
  if up or down:
   touch='AMBIGUOUS' if up and down else 'FAVOURABLE' if (up and d>0 or down and d<0) else 'ADVERSE';break
 return {'signed_points':d*(bars[-1]['close']-spot),'mfe':max(0,max(b['high']-spot if d>0 else spot-b['low'] for b in bars)),'mae':max(0,max(spot-b['low'] if d>0 else b['high']-spot for b in bars)),'first_touch':touch}
def run():
 OUT.mkdir(parents=True,exist_ok=True);files=[Path(__file__)];events=[];audits={}
 fp=Path('C:/NiftyData/history/futures_live/NSE_FO_48704_5m.csv')
 fut={datetime.fromisoformat(r['timestamp']):r for r in read(fp)} if fp.exists() else {}
 if fp.exists():files.append(fp)
 for day in DAYS:
  base=ROOT/'data'/day;files += [base/'market_snapshots.csv',base/'candles_1m.csv']
  raw=read(files[-2]);minute={datetime.fromisoformat(r['timestamp']):{k:float(r[k]) for k in ['open','high','low','close']} for r in read(files[-1]) if r['instrument_key']=='NSE_INDEX|Nifty 50' and r['closed'].lower()=='true'}
  unique={};skips=Counter();valid=[];last=None
  for r in raw:
   t=datetime.fromisoformat(r['timestamp'])
   if t.date().isoformat()==day and time(9,20)<=t.time()<time(15,15):unique.setdefault(r['candle_start'],r)
  for r in sorted(unique.values(),key=lambda r:r['timestamp']):
   t=datetime.fromisoformat(r['timestamp']);start=t.replace(second=0,microsecond=0)
   if start<t:start+=timedelta(minutes=1)
   if (start+timedelta(minutes=30)).time()>time(15,15):skips['after_close']+=1;continue
   slots=[start+timedelta(minutes=i) for i in range(30)]
   if not all(k in minute for k in slots):skips['incomplete_path']+=1;continue
   spot=num(r['spot']);atr=num(r['atr'])
   if not spot or not atr or atr<=0:skips['invalid_price_atr']+=1;continue
   e=dict(day=day,time=t.isoformat(),minute=t.hour*60+t.minute,spot=spot,atr=atr)
   for k in FEATURES:e[k]=num(r.get(k))
   c,p=num(r['call_oi_change']),num(r['put_oi_change'])
   e['oi_asymmetry']=(p-c)/(abs(p)+abs(c)) if c is not None and p is not None and abs(c)+abs(p)>0 else None
   before=minute.get(start-timedelta(minutes=16));e['prior15']=spot-before['close'] if before else None
   ft=datetime.fromisoformat(r['candle_start']);f=fut.get(ft);prev=fut.get(ft-timedelta(minutes=5))
   if f:
    e['futures_basis']=num(f['close'])-spot;e['futures_volume']=num(f['volume']);e['futures_oi_change']=num(f['oi'])-num(prev['oi']) if prev else None
   path=[minute[k] for k in slots];e['forward_points']=path[-1]['close']-spot
   d=sign(e['oi_asymmetry']) if e['oi_asymmetry'] is not None else 0;e['oi_direction']=d
   if d:e.update(path_stats(spot,atr,path,d))
   for k in FEATURES:e['delta_'+k]=e[k]-last[k] if last and e[k] is not None and last[k] is not None and t-datetime.fromisoformat(last['time'])<=timedelta(minutes=6) else None
   valid.append(e);last=e
  events+=valid
  audits[day]={'raw_snapshots':len(raw),'continuous_snapshots':len(unique),'complete_paths':len(valid),'skips':dict(skips),'first_snapshot':raw[0]['timestamp'],'last_snapshot':raw[-1]['timestamp'],'first_spot':num(raw[0]['spot']),'last_continuous_spot':num(list(unique.values())[-1]['spot']) if unique else None,'futures_joined':sum(e['futures_basis'] is not None for e in valid)}
 correlations={day:{k:{'level':corr([(e[k],e['forward_points']) for e in events if e['day']==day]),'change':corr([(e['delta_'+k],e['forward_points']) for e in events if e['day']==day])} for k in FEATURES} for day in DAYS}
 anchors=[]
 for day in DAYS:
  until=None
  for e in [x for x in events if x['day']==day and x['oi_direction']]:
   t=datetime.fromisoformat(e['time'])
   if until and t<until:continue
   anchors.append(e);until=t+timedelta(minutes=31)
 summaries={}
 for day in DAYS:
  g=[e for e in anchors if e['day']==day]
  summaries[day]={'n':len(g),'oi_mean':st.mean(e['signed_points'] for e in g) if g else None,'mfe':st.mean(e['mfe'] for e in g) if g else None,'mae':st.mean(e['mae'] for e in g) if g else None,'first_touch':dict(Counter(e['first_touch'] for e in g)),'momentum_mean':st.mean(sign(e['prior15'])*e['forward_points'] for e in g if e['prior15'] is not None) if any(e['prior15'] is not None for e in g) else None}
 matched=[];used=set()
 for i,e in enumerate(anchors):
  if i in used or e['prior15'] is None or e['distance_from_vwap_atr'] is None:continue
  candidates=[(j,x) for j,x in enumerate(anchors) if j not in used and j!=i and x['day']!=e['day'] and x['oi_direction']!=e['oi_direction'] and x['prior15'] is not None and sign(x['prior15'])==sign(e['prior15']) and abs(x['minute']-e['minute'])<=60 and x['distance_from_vwap_atr'] is not None and abs(x['distance_from_vwap_atr']-e['distance_from_vwap_atr'])<=1]
  if candidates:
   j,x=min(candidates,key=lambda z:abs(z[1]['minute']-e['minute']));used.update((i,j));matched.append({'a':e['time'],'b':x['time'],'positive_minus_negative':e['oi_direction']*(e['forward_points']-x['forward_points'])})
 report={'classification':'EXPOSED_POST_HOC_DESCRIPTIVE','audits':audits,'spearman':correlations,'nonoverlap':summaries,'matched_pairs':matched,'futures_provenance':'RETROSPECTIVE_HISTORY_NO_RECEIPT_TIME','hashes':{str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in files}}
 (OUT/'results.json').write_text(json.dumps(report,indent=2),encoding='utf-8')
 if events:
  with (OUT/'events.csv').open('w',newline='',encoding='utf-8') as f:
   w=csv.DictWriter(f,fieldnames=sorted({k for e in events for k in e}));w.writeheader();w.writerows(events)
 print(json.dumps({k:report[k] for k in ['audits','nonoverlap','matched_pairs','spearman']},indent=2))
if __name__=='__main__':run()
