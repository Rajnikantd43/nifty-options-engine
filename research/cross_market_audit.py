"""Read-only remediation evidence; never reads forward outcomes or contacts providers."""
import csv
import hashlib
import json
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
OUT=ROOT/'data/research/cross_market_independent_audit'
INTEL=Path('C:/NiftyData/intel')


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    from app.config.settings import load_settings
    from app.utils.time_utils import IST
    from intel.sources.relevance_rule import excluded
    from app.reports.morning_brief import source_health
    now=datetime.now(IST)
    cfg=json.loads((ROOT/'intel/intel_config_news.json').read_text())
    settings=load_settings()
    OUT.mkdir(parents=True,exist_ok=True)
    protected=[ROOT/'data/research/morning_brief/ledger.csv',
        Path('C:/NiftyData/history/index/NIFTY_5m_2026-10.csv'),
        Path('C:/NiftyData/history/index/VIX_5m_2026-10.csv')]
    protected += list((ROOT/'data/research/candidates').glob('*'))
    hashes={str(p):digest(p) for p in protected if p.is_file()}
    result=dict(observed_at=now.isoformat(),
        safe_settings=dict(ai_required=settings.ai.required,live_trading=settings.enable_live_trading,
            exchange_holidays=settings.risk.exchange_holidays),
        configuration=dict(daily=cfg['sources']['global_indices']['options']['daily'],
            quote_rotation=cfg['sources']['global_indices']['options']['quote'],
            sources=list(cfg['sources']),poll_seconds=cfg['poll_interval_seconds']),
        source_health=source_health(INTEL,now))
    status=json.loads((INTEL/'collector_status.json').read_text())
    result['collector']={k:status.get(k) for k in ('state','pid','started_at','updated_at','cycles','stats','sources')}
    latest={}; sessions=defaultdict(Counter); hsi=[]
    for p in sorted((INTEL/'global_indices').glob('2026-10-*.jsonl')):
        if p.stem>'2026-10-20': continue
        for line in p.read_text(encoding='utf-8').splitlines():
            if not line.strip(): continue
            r=json.loads(line); q=r.get('payload') or {}; key=q.get('instrument_key')
            if not key: continue
            sessions[p.stem][key]+=1
            sample={k:r.get(k) for k in ('status','available_at','observed_at','quality_flags','record_id','revision')}
            sample.update({k:q.get(k) for k in ('last_trade_time','last_price','instrument_key')})
            if key not in latest or (sample['available_at'] or '')>(latest[key]['available_at'] or ''):
                latest[key]=sample
            if key=='GLOBAL_INDEX|^HSI': hsi.append(sample)
    result['global_latest']=latest
    result['global_counts_by_day']=sessions
    result['hsi_last_records']=sorted(hsi,key=lambda r:r['available_at'])[-8:]
    raw={}; labels=[]
    for source in ('public_news_feeds','market_news'):
        for p in sorted((INTEL/source).glob('2026-10-*.jsonl')):
            if not '2026-10-12'<=p.stem<='2026-10-20': continue
            for line in p.read_text(encoding='utf-8').splitlines():
                if not line.strip(): continue
                r=json.loads(line)
                if source=='public_news_feeds': raw[(r['record_id'],r['revision'])]=r
                else: labels.append(r)
    seen=set(); excluded_labels=Counter(); rule_records=0; missing_parent=0
    for r in labels:
        q=r.get('payload') or {}
        if q.get('model')=='rule': rule_records+=1; continue
        k=(q.get('source_record_id'),q.get('article_revision'))
        if k in seen: continue
        seen.add(k)
        parent=raw.get(k)
        if not parent: missing_parent+=1; continue
        if excluded(parent): excluded_labels[(q.get('scope'),q.get('importance'))]+=1
    result['news_audit']=dict(raw_records=len(raw),label_rows=len(labels),rule_records=rule_records,
        unmatched_label_parent=missing_parent,excluded_previous_labels={str(k):v for k,v in excluded_labels.items()})
    ledger=ROOT/'data/research/morning_brief/ledger.csv'
    if ledger.exists():
        rows=list(csv.DictReader(ledger.open(encoding='utf-8-sig')))
        result['brief_ledger_metadata']=[{k:r.get(k) for k in ('day','generated_at','lean_version','gap_state','sources_state')} for r in rows]
        result['brief_ledger_columns']=list(rows[0]) if rows else []
    # File metadata only: do not inspect any emerging forward outcomes.
    result['vx1_files']=[dict(name=p.name,size=p.stat().st_size,sha256=digest(p))
                         for p in (ROOT/'data/research/vx1_forward').glob('*') if p.is_file()]
    code=['app/reports/morning_brief.py','scripts/morning_brief.py','app/reports/early_alerts.py',
          'scripts/early_alerts.py','research/decision/vx1_forward.py','intel/collector.py',
          'intel/sources/global_indices.py','intel/sources/relevance_rule.py','intel/sources/market_news.py',
          'intel/sources/news_sentiment.py','intel/intel_config_news.json','app/market_data/session.py']
    result['code_hashes']={s:digest(ROOT/s) for s in code}
    result['protected_hashes']=hashes
    result['protected_changed_during_read']=[p for p,h in hashes.items() if digest(Path(p))!=h]
    (OUT/'facts-20261020.json').write_text(json.dumps(result,indent=2),encoding='utf-8')
    print(json.dumps({k:v for k,v in result.items() if k not in ('collector','code_hashes','protected_hashes','global_counts_by_day')},indent=2))


if __name__=='__main__': main()
