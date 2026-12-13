"""One explicitly requested, paid AI debate on the latest recorded snapshot.

No broker calls, forecast backdating, trading actions or email delivery.
"""
from datetime import datetime
from io import StringIO
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config.settings import load_settings
from app.analysis.shadow_debate import ShadowDebate, render
from app.analysis.shadow_agents import chart_payload
from app.analysis.ai_analyzer import build_payload
from app.analysis.signal_engine import evaluate
from app.engine.analysis_engine import AnalysisEngine
from app.alerts.manager import AlertManager
from app.alerts.console import ConsoleNotifier
from app.risk.risk_engine import RiskEngine, DayState
from app.replay.recorded_inputs import decode
from app.replay.replay_engine import load_candles
from app.storage.csv_store import CsvStore
from app.utils.time_utils import now_ist


def main():
    settings = load_settings()
    store = CsvStore(settings, now_ist().date())
    rows = store.read('decision_inputs.csv')
    if not rows:
        raise SystemExit('No recorded inputs today. No API calls made.')
    row = max(rows, key=lambda r: datetime.fromisoformat(r['timestamp']))
    inputs, saved, *_ = decode(row['input_json'], settings, load_candles(store, 5))
    alerts = AlertManager(saved, [ConsoleNotifier(StringIO())])
    engine = AnalysisEngine(saved, RiskEngine(saved, DayState(day=inputs.now.date())), alerts)
    snapshot = engine.build_snapshot(inputs)
    signal = evaluate(timestamp=snapshot.timestamp, spot=snapshot.spot,
        technical=snapshot.technical, structure=snapshot.structure, levels=snapshot.levels,
        volatility=snapshot.volatility, option_metrics=snapshot.option_metrics,
        regime=snapshot.regime, health=snapshot.health, settings=saved)
    payload = build_payload(snapshot, signal)
    payload['source_health'] = {'may_signal': snapshot.health.may_signal,
                               'blocking_reasons': list(snapshot.health.blocking_reasons)}
    payload['closed_candles_5m'] = chart_payload(inputs.closed_candles, snapshot.timestamp)
    report = ShadowDebate(settings).run(payload, recorded_test=True)
    if report.get('report_path'):
        path = Path(report['report_path']).with_suffix('.md')
        path.write_text(render(report), encoding='utf-8')
        print('Readable report:', path)
    print(render(report))
    return 0 if report['status'] == 'AVAILABLE' else 1


if __name__ == '__main__':
    raise SystemExit(main())
