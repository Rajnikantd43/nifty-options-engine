"""Bounded, read-only daily research on recorded sessions; never promotes rules.

python -m research.session_learning --through YYYY-MM-DD
Incomplete sessions remain diagnostic evidence, never qualified performance.
"""
import argparse
import hashlib
import json
import subprocess
import sys
from collections import Counter
from datetime import date, datetime, time
from pathlib import Path

from app.utils.durable_artifacts import atomic_json
from app.utils.session_lock import SessionLock
from app.utils.time_utils import IST
from research.lab import recent_sessions as recent
from research.lab.registry import write_immutable_json

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / 'research/reports/session_learning'
INPUTS = ('candles_5m.csv', 'candles_1m.csv', 'market_snapshots.csv',
          'system_events.csv', 'signals.csv')
PROTOCOL = ROOT / 'research/protocols/session_learning_v1.json'


def status(output=OUTPUT):
    try:
        record = json.loads((Path(output) / 'latest.json').read_text(encoding='utf-8'))
        if not isinstance(record, dict):
            raise ValueError('invalid status')
        return record
    except (OSError, ValueError):
        return {'state': 'NOT RUN'}


def finality(data, day, runs):
    """Independent reporting classification; never changes the strict evidence gate."""
    reasons = []
    records = [r for r in runs if r.get('day') == day]
    if not records:
        reasons.append('NO_RUN_MANIFEST')
    else:
        latest = max(records, key=lambda r: r.get('started_at', ''))
        if latest.get('state') != 'CLOSED':
            reasons.append('RUN_NOT_CLOSED')
        for field in ('shadow_state', 'orderflow_state'):
            if latest.get(field) != 'DRAINED':
                reasons.append(field.upper() + '_NOT_DRAINED')
        for name, value in latest.get('cleanup', {}).items():
            if value != 'DRAINED':
                reasons.append('CLEANUP_' + name.upper() + '_' + str(value))
    events = recent.rows(data / day / 'system_events.csv') if (data / day / 'system_events.csv').exists() else []
    try:
        end = datetime.fromisoformat(events[-1]['timestamp'])
        if (events[-1].get('event') != 'session ended' or end.tzinfo is None
                or end.astimezone(IST).date().isoformat() != day
                or end.astimezone(IST).time() < time(15, 30)):
            raise ValueError('no final close')
        if records and end < datetime.fromisoformat(latest['started_at']):
            raise ValueError('old shutdown')
    except (ValueError, TypeError, KeyError, IndexError):
        reasons.append('FINAL_SESSION_END_UNVERIFIED')
    return reasons


def evaluate(bundle, readiness):
    """Fixed-rule monitoring, not another parameter search or strategy admission."""
    days, data, quality, _, warmup = bundle
    families = []
    for family, rule in recent.RULES.items():
        daily = []
        prior_bars = warmup['bars']
        for day in days:
            available_warmup = dict(warmup, bars=prior_bars)
            prior_bars += len(day.bars)
            issues = list(readiness[day.date])
            if family == 'S1' and (day.expected <= 0 or day.index_of('15:10') is None):
                daily.append({'day': day.date, 'state': 'NOT_EVALUATED',
                              'reasons': issues + ['PRIOR_VIX_OR_EXIT_BAR_MISSING']})
                continue
            result = rule(day)
            if not isinstance(result, dict):
                daily.append({'day': day.date, 'state': 'NO_SIGNAL', 'reason': result,
                              'reasons': issues, 'quality_caveat': bool(data[day.date]['bad'])})
                continue
            trade = dict(result)
            issues += recent.qualify(day, trade, data, quality, available_warmup)
            daily.append({'day': day.date, 'state': 'QUARANTINED' if issues else 'QUALIFIED_SIMULATION',
                          'reasons': issues, 'trade': trade})
        qualified = [r['trade'] for r in daily if r['state'] == 'QUALIFIED_SIMULATION']
        families.append({'family': family, 'decision': 'EXPLORATORY_ONLY', 'daily': daily,
                         'qualified_trades': len(qualified),
                         'quarantined_trades': sum(r['state'] == 'QUARANTINED' for r in daily),
                         'net_index_points': sum(t['net'] for t in qualified) if qualified else None,
                         'double_fixed_cost_points': sum(t['net'] - recent.screen.FRICTION_POINTS for t in qualified) if qualified else None,
                         'no_trade_baseline_points': 0,
                         'comparison_scope': 'same qualified trade opportunities; no-trade baseline is zero'})
    return families


def render(report):
    lines = [f"# Session research through {report['through']}", '',
             'Exploratory monitoring of fixed rules on newly recorded data. No training or promotion.',
             'Index-point cost proxy only: no executable option fills or rupee-profit claims.', '',
             '| Session | Research readiness | Gappy/inconsistent 5m slots |', '|---|---|---:|']
    for day, item in report['sessions'].items():
        lines.append(f"| {day} | {', '.join(item['reasons']) or 'FINAL'} | {len(item['quality'].get('unqualified_5m_slots', []))} |")
    lines += ['', '| Fixed benchmark | Qualified trades | Quarantined trades | Net points | Double fixed cost |',
              '|---|---:|---:|---:|---:|']
    for f in report['families']:
        net = f['net_index_points'] if f['net_index_points'] is not None else 'n/a'
        stress = f['double_fixed_cost_points'] if f['double_fixed_cost_points'] is not None else 'n/a'
        lines.append(f"| {f['family']} | {f['qualified_trades']} | {f['quarantined_trades']} | {net} | {stress} |")
    lines += ['', 'No-trade baseline: zero on the same qualified opportunities. Families may overlap; do not sum them.',
              'These previously rejected/insufficient-evidence rules are diagnostics, not revived candidates.', '',
              '## Findings and next work', '']
    lines += ['- ' + item for item in report['findings']]
    lines += ['', '## Latest-session rule outcomes', '']
    for f in report['families']:
        for row in f['daily']:
            if row['day'] == report['through']:
                lines.append(f"- {f['family']}: {row['state']}; {row.get('reason') or '; '.join(row['reasons']) or 'complete recorded path'}")
    lines += ['', '## Limits', '', *['- ' + x for x in recent.LIMITS],
              '- Warm-up requires 72 bars available before that session; earlier reviewed sessions may provide them.',
              '- Monitoring windows overlap: never pool successive reports as independent samples.',
              '- Index pseudo-VWAP is an unweighted typical-price average, not traded futures VWAP.',
              '- No protected VX1/DW outcomes, hidden scores or experiment registries were read or changed.',
              '- Partial sessions remain visible for diagnosis but are excluded from qualified performance.']
    return '\n'.join(lines) + '\n'


def run(data, through, output=OUTPUT, *, now=None):
    data, output = Path(data), Path(output)
    now = now or datetime.now(IST)
    through = date.fromisoformat(str(through)).isoformat()
    if through > now.astimezone(IST).date().isoformat():
        raise ValueError('future cutoff refused')
    output.mkdir(parents=True, exist_ok=True)
    lock, trading = SessionLock(output / 'worker.lock'), SessionLock(data / 'RUNNING.lock')
    if not lock.acquire():
        raise RuntimeError('research worker already running')
    try:
        if not trading.acquire():
            raise RuntimeError('active trading writer; research deferred')
        protocol = json.loads(PROTOCOL.read_text(encoding='utf-8'))
        for relative, expected in protocol['rule_hashes'].items():
            if recent.digest(ROOT / relative) != expected:
                raise ValueError('frozen research rule changed; protocol revision required')
        selected = sorted(p.name for p in data.iterdir() if p.is_dir()
                          and len(p.name) == 10 and p.name[4:5] == '-'
                          and protocol['first_recorded_session'] <= p.name <= through
                          and (p / 'candles_5m.csv').exists())[-20:]
        if not selected or selected[-1] != through:
            raise ValueError('requested session candles missing')
        sources = {str(data / d / name): recent.digest(data / d / name)
                   for d in selected for name in INPUTS if (data / d / name).exists()}
        runs = []
        for path in sorted((data / 'runs').glob('*.json')):
            # Run manifests contain operational metadata only, never hidden research scores.
            record = json.loads(path.read_text(encoding='utf-8'))
            if record.get('day') in selected:
                runs.append(record)
                sources[str(path)] = recent.digest(path)
        readiness = {d: finality(data, d, runs) for d in selected}
        if 'FINAL_SESSION_END_UNVERIFIED' in readiness[through] or 'RUN_NOT_CLOSED' in readiness[through]:
            raise ValueError('latest session is not closed; research deferred')
        last_event = recent.rows(data / through / 'system_events.csv')[-1]
        if datetime.fromisoformat(last_event['timestamp']) > now:
            raise ValueError('future shutdown timestamp; research deferred')
        code = {str(p): recent.digest(p) for p in (Path(__file__), Path(recent.__file__), PROTOCOL,
                ROOT / 'research/screen.py', ROOT / 'research/screen_round4.py')}
        manifest = {'protocol': protocol, 'source_hashes': sources, 'code_hashes': code,
                    'through': through, 'sessions': selected, 'holdout': False, 'promotion_allowed': False}
        fingerprint = hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()[:20]
        directory = output / (through + '-' + fingerprint)
        # Registration precedes all rule evaluation; fingerprints make retries idempotent.
        write_immutable_json(directory, 'registration.json', manifest)
        if (directory / 'complete.json').exists():
            completed = json.loads((directory / 'complete.json').read_text(encoding='utf-8'))
            if completed['report_sha256'] != recent.digest(directory / 'report.json'):
                raise ValueError('completed research artifact changed; manual review required')
            report = json.loads((directory / 'report.json').read_text(encoding='utf-8'))
        else:
            bundle = recent.load_sessions(data, selected[0], through)
            for d in selected:
                if (data / d / 'candles_1m.csv').exists():
                    _, zero, _ = recent.parse_bars(recent.rows(data / d / 'candles_1m.csv'), d, 1)
                    if zero:
                        readiness[d].append('ZERO_TICK_MINUTE_BARS')
                # 30 Oct (Codex release review): a session the loader excluded (e.g. missing
                # 1-minute candles) was never evaluated, so it cannot be labelled FINAL.
                if (bundle[2].get(d) or {'excluded': 'missing candles'}).get('excluded'):
                    readiness[d].append('PRICE_DATA_EXCLUDED')
            families = evaluate(bundle, readiness)
            sessions = {d: {'reasons': readiness[d], 'quality': bundle[2].get(d, {'excluded': 'missing candles'})} for d in selected}
            blocked = Counter(reason for r in sessions.values() for reason in r['reasons'])
            findings = [f"{reason}: {count} session(s); preserve quarantine until objectively reconciled."
                        for reason, count in sorted(blocked.items())]
            gaps = sum(bool(s['quality'].get('unqualified_5m_slots')) for s in sessions.values())
            findings += [f'{gaps} session(s) contain missing/inconsistent decision bars; prioritize feed/bar reconciliation.',
                         'Next experiment: pre-register option bid/ask replay of qualified setups, with fees, spread and slippage; unavailable fills remain unpriced.',
                         'Next experiment: paired regime/entry-timing analysis on fresh sessions; do not tune on these exposed outcomes.',
                         'No strategy admission: this monitor cannot establish a profitable options strategy.']
            activity = {}
            for d in selected:
                path = data / d / 'signals.csv'
                rows = recent.rows(path) if path.exists() else []
                # Last row for each decision candle, rather than counting restarts twice.
                unique = {r.get('candle_start') or r.get('timestamp'): r for r in rows}
                activity[d] = {'decision_counts': dict(Counter(r.get('final_decision', 'UNKNOWN') for r in unique.values())),
                               'duplicate_rows': len(rows) - len(unique)}
            findings.insert(0, f"Latest session {through}: recorded decision counts {activity[through]['decision_counts']}; "
                            'blocked signals are diagnostics, not executable missed profits.')
            report = {'through': through, 'classification': 'EXPLORATORY_SESSION_MONITOR',
                      'promotion_allowed': False, 'sessions': sessions, 'families': families,
                      'findings': findings, 'activity': activity,
                      'registration': str(directory / 'registration.json')}
            if any(not Path(p).exists() or recent.digest(Path(p)) != h for p, h in {**sources, **code}.items()):
                raise RuntimeError('research inputs changed; no final report')
            write_immutable_json(directory, 'report.json', report)
            (directory / 'report.md').write_text(render(report), encoding='utf-8')
            write_immutable_json(directory, 'complete.json', {'report_sha256': recent.digest(directory / 'report.json')})
        if any(not Path(p).exists() or recent.digest(Path(p)) != h for p, h in {**sources, **code}.items()):
            raise RuntimeError('research inputs changed; status not finalized')
        quarantined = (any(s['reasons'] for s in report['sessions'].values())
                       or any(f.get('quarantined_trades') for f in report['families']))
        summary = {'state': 'COMPLETE_WITH_QUARANTINE' if quarantined else 'COMPLETE',
                   'through': through, 'artifact': str(directory / 'report.md'), 'updated_at': now.isoformat(),
                   'sessions': len(report['sessions']), 'findings': report['findings'],
                   'families': [{k: f[k] for k in ('family', 'qualified_trades', 'quarantined_trades', 'net_index_points')} for f in report['families']]}
        atomic_json(output / 'latest.json', summary)
        return summary
    except Exception as error:
        atomic_json(output / 'latest.json', {'state': 'DEFERRED', 'through': through,
                                            'error': str(error), 'updated_at': now.isoformat()})
        raise
    finally:
        trading.release()
        lock.release()


def after_session(data, day):
    """Bounded isolated child: research failure cannot restart or alter the engine."""
    try:
        result = subprocess.run([sys.executable, '-m', 'research.session_learning', '--data', str(data),
                                 '--through', str(day)], cwd=ROOT, capture_output=True, text=True, timeout=120)
        return {'returncode': result.returncode, 'detail': result.stdout[-1000:]}
    except subprocess.TimeoutExpired:
        atomic_json(OUTPUT / 'latest.json', {'state': 'DEFERRED', 'through': str(day), 'error': '120s research deadline exceeded'})
        return {'returncode': 124, 'detail': 'Research deadline exceeded; retry offline.'}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--through', required=True)
    parser.add_argument('--data', type=Path, default=ROOT / 'data')
    args = parser.parse_args()
    try:
        print(json.dumps(run(args.data, args.through), indent=2))
    except Exception as error:
        print(json.dumps({'state': 'DEFERRED', 'error': str(error)}))
        sys.exit(1)
