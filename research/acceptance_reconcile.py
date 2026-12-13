"""Offline acceptance audit of recorded cycle decisions; no journal writes."""
import csv
import json
import hashlib
import io
from datetime import date
from pathlib import Path
from app.config.settings import load_settings
from app.replay.replay_engine import ReplayEngine
from app.alerts.manager import AlertManager, AlertState
from app.alerts.console import ConsoleNotifier
from app.reports.daily_report import build
from app.storage.csv_store import CsvStore


def main():
    settings = load_settings()
    audits = []
    for day in (date(2026,10,8), date(2026,10,9), date(2026,10,12), date(2026,10,13)):
        store = CsvStore(settings, day)
        replay = ReplayEngine(settings, day, alerts=AlertManager(settings, [ConsoleNotifier(io.StringIO())], AlertState())).run()
        signals = {r['timestamp']:r for r in store.read('signals.csv')}
        mismatches = []
        for cycle in replay.cycles:
            stamp = cycle.snapshot.timestamp.replace(microsecond=0).isoformat()
            recorded = signals.get(stamp)
            if not recorded or recorded['final_decision'] != str(cycle.decision):
                mismatches.append(dict(timestamp=stamp, recorded=recorded.get('final_decision') if recorded else None, replay=str(cycle.decision), replay_notes=list(cycle.notes)))
        summary = build(settings, store)
        latest = {r['position_id']:r for r in store.read('paper_trades.csv')}
        priced = [r for r in latest.values() if r['status']=='CLOSED' and r.get('exit_premium') and r.get('total_pnl')]
        ledger_net = sum(float(r['total_pnl']) for r in priced)
        audits.append(dict(day=str(day), replay_cycles=len(replay.cycles), mismatches=mismatches,
                           paper_net=summary.net_pnl, ledger_net=ledger_net,
                           ledger_matches=abs(summary.net_pnl-ledger_net)<0.01,
                           warnings=replay.warnings,
                           source_hashes={n:hashlib.sha256(store.path(n).read_bytes()).hexdigest() for n in ('decision_inputs.csv','signals.csv','paper_trades.csv') if store.path(n).exists()},
                           limitation='Cycle replay only; exact intracycle fill/position parity and independent source accuracy are separate gates'))
    target = Path(__file__).resolve().parent/'reports/stabilization-reconciliation.json'
    target.write_text(json.dumps(audits, indent=2), encoding='utf-8')
    print(json.dumps([{k:v for k,v in a.items() if k not in ('source_hashes','warnings','limitation')} for a in audits],indent=2))


if __name__ == '__main__': main()
