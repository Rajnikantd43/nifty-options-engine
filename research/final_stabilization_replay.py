"""Independent paired core replay (not an OS/runtime acceptance test).

Uses the recorded decoder, but not stabilization_parity.py's replay or classifiers.
Loads baseline engine source from Git; candidate uses real HELD/release outbox.
No provider calls. Full positions, proposals and journal calls are compared.
"""
import csv
import dataclasses as dc
import importlib.util
import json
import logging
import sys
import time
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace

SOURCE, DATA, OUT, BASE = (Path(p).resolve() for p in sys.argv[1:5])
sys.path.insert(0, str(SOURCE))
from app.config.settings import Settings, StorageConfig
from app.engine.analysis_engine import AnalysisEngine
from app.alerts.manager import AlertManager, AlertState
from app.alerts.outbox import OutboxAlerts
from app.alerts.base import DeliveryResult
from app.storage.csv_store import CsvStore
from app.replay.recorded_inputs import decode
from app.replay.replay_engine import load_candles, _RecordedAIConfig
from app.risk.risk_engine import RiskEngine, DayState
from app.market_data.models import SystemHealth

logging.disable(logging.CRITICAL)
csv.field_size_limit(10**9)
spec = importlib.util.spec_from_file_location('independent_baseline', BASE)
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)

def clean(x):
    if dc.is_dataclass(x):
        return clean(dc.asdict(x))
    if isinstance(x, dict): return {str(k):clean(v) for k,v in x.items()}
    if isinstance(x, (list,tuple)): return [clean(v) for v in x]
    if isinstance(x, (date,datetime)): return x.isoformat()
    return x

def result(r):
    return {k:clean(getattr(r,k)) for k in ('decision','signal','ai','contract','plan','risk','position','notes','alert_sent')}

class Journal:
    healthy = True
    def __init__(self): self.events=[]; self.store=self
    def append_one(self,*args): return True
    def write_paper_trade(self,p):
        self.events.append(('POSITION',clean(p)))
        return True
    def write_alert(self,*args,**kw): return True # delivery receipt semantics assessed separately
    def write_signal(self,r): self.events.append(('SIGNAL',result(r))); return True
    def cycle(self,r,**kw): self.events.append(('CYCLE',result(r))); return True
    def write_candles(self,*args,**kw): return True

class Notifier:
    name='email'; last_error=''
    def __init__(self): self.messages=[]
    def configured(self): return True
    def healthy(self): return True
    def send(self,s,b): self.messages.append((s,b)); return DeliveryResult('email',True,1)

def rows(folder,name):
    p=folder/name
    if not p.exists(): return []
    with p.open(encoding='utf-8',newline='') as f: return list(csv.DictReader(f))

def number(v): return float(v) if v else None

def run(folder, mode):
    day=date.fromisoformat(folder.name)
    settings=Settings(storage=StorageConfig(data_dir=str(DATA),log_dir=str(OUT/'logs')),
                      paper_entry_policy='recoverable' if mode=='candidate' else 'strict')
    store=CsvStore(settings,day)
    candles=load_candles(store,5)
    notifier=Notifier()
    alerts=AlertManager(settings,[notifier],AlertState())
    if mode=='candidate': alerts=OutboxAlerts(alerts,OUT/'outboxes'/folder.name,policy='recoverable',recovery=0)
    journal=Journal()
    risk=RiskEngine(settings,DayState(day=day))
    engine=(AnalysisEngine if mode=='candidate' else module.AnalysisEngine)(settings,risk,alerts,journal=journal)
    updates=sorted(rows(folder,'position_updates.csv'),key=lambda r:r['timestamp'])
    index=0; seen=set(); cycles=[]; exits=[]; live_updates_without_contract=0
    def update(u):
        nonlocal live_updates_without_contract
        if engine.position is not None and engine.position.is_open:
            live_updates_without_contract+=1
        r=engine.monitor_price(datetime.fromisoformat(u['timestamp']),float(u['spot']),number(u.get('premium')))
        if r: exits.append(result(r))
    for row in rows(folder,'decision_inputs.csv'):
        if row['timestamp'] in seen: continue
        seen.add(row['timestamp'])
        inputs,saved,lot,ai,enabled=decode(row['input_json'],settings,candles)
        # Explicit, separately labelled Oct22 infrastructure counterfactual from the written specification.
        if day.isoformat()=='2026-10-22':
            reasons=tuple(r for r in inputs.health.blocking_reasons if r not in
                ('data directory is not writable','required remote alert delivery is unavailable','required AI review is unavailable'))
            inputs=dc.replace(inputs,health=dc.replace(inputs.health,blocking_reasons=reasons,
                 status=SystemHealth.UNHEALTHY if reasons else SystemHealth.HEALTHY))
        saved=dc.replace(saved,ai=_RecordedAIConfig(enabled=enabled,required=saved.ai.required),
                         alerts=dc.replace(saved.alerts,require_remote=True))
        engine.settings=risk.settings=alerts.settings=saved
        risk.lot_size_override=lot
        engine.analyzer=SimpleNamespace(available=lambda a=ai:a.available,analyse=lambda *_,a=ai:a)
        while index<len(updates) and datetime.fromisoformat(updates[index]['timestamp'])<inputs.now:
            update(updates[index]); index+=1
        r=engine.run_cycle(inputs)
        cycles.append({'timestamp':row['timestamp'],**result(r)})
        if mode=='candidate':
            # Acknowledge deterministic local transport before the next virtual-time step.
            deadline=time.monotonic()+5
            while alerts.released and time.monotonic()<deadline: time.sleep(.01)
    for u in updates[index:]: update(u)
    if engine.position is not None and engine.position.is_open and engine.last_snapshot is not None:
        exits.append(result(engine.force_close(engine.last_snapshot)))
    if mode=='candidate':
        deadline=time.monotonic()+5
        while (not alerts.delivery.idle() or not alerts.io.idle()) and time.monotonic()<deadline: time.sleep(.01)
        alerts.close()
    return {'cycles':cycles,'exits':exits,'positions':[clean(p) for p in engine.closed_positions],
            'journal':journal.events,'notifications':notifier.messages,
            'unidentified_quote_updates_applied':live_updates_without_contract}

def diff(a,b,path=''):
    if isinstance(a,dict) and isinstance(b,dict):
        return sum((diff(a.get(k),b.get(k),path+'/'+k) for k in sorted(a.keys()|b.keys())),[])
    if isinstance(a,(list,tuple)) and isinstance(b,(list,tuple)):
        if len(a)!=len(b): return [{'path':path,'kind':'length','baseline':len(a),'candidate':len(b)}]
        return sum((diff(x,y,path+'/'+str(i)) for i,(x,y) in enumerate(zip(a,b))),[])
    return [] if a==b else [{'path':path,'baseline':a,'candidate':b}]

OUT.mkdir(parents=True,exist_ok=True)
summary={}
for folder in sorted(DATA.iterdir()):
    if not folder.is_dir() or not (folder/'decision_inputs.csv').exists(): continue
    runs={mode:run(folder,mode) for mode in ('baseline','candidate')}
    (OUT/(folder.name+'.json')).write_text(json.dumps(runs,indent=1,default=str))
    differences=diff(runs['baseline'],runs['candidate'])
    summary[folder.name]={'cycles':len(runs['baseline']['cycles']),
        'positions':len(runs['candidate']['positions']), 'differences':differences}
    print(folder.name,summary[folder.name]['cycles'], 'positions',summary[folder.name]['positions'], 'differences',len(differences),flush=True)
(OUT/'summary.json').write_text(json.dumps(summary,indent=1,default=str))
