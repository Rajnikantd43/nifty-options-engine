"""Independent intended-invariant tests. Failures are audit findings, not xfails.

Run a copy in the fingerprinted candidate test sandbox. Synthetic transports only.
"""
import json
import threading
import time
from dataclasses import replace
from datetime import timedelta

import pytest
from app.engine.live_safety import LiveSafety
from app.market_data.models import Decision
from tests.test_engine_stabilization import flat_runner, records
from tests.test_oct21_incident_safety import eventually


@pytest.mark.parametrize('failure', ['blocked', 'failed'])
def test_entry_notice_requires_durable_position_commit(tmp_path, monkeypatch, failure):
    runner, safety, sent, inputs = flat_runner(tmp_path, monkeypatch, 'recoverable', 0)
    release = threading.Event()
    raw = runner.journal.target
    original = raw.write_paper_trade
    def injected(position):
        if failure == 'blocked':
            release.wait(10)
            return original(position)
        return False
    raw.write_paper_trade = injected
    try:
        result = runner.engine.run_cycle(inputs)
        eventually(lambda: bool(sent))
        states = raw.store.read('position_state.csv')
        evidence = {'decision':str(result.decision), 'sent':len(sent),
                    'durable_position_rows':len(states), 'persistence':runner.journal.persistence_status()}
        assert states, evidence  # An OPENED notice must have a recoverable durable position.
    finally:
        release.set()
        raw.write_paper_trade = original
        safety.close()


def test_next_day_armed_crash_cannot_assume_flat_without_commit_record(tmp_path, monkeypatch):
    runner, safety, _, inputs = flat_runner(tmp_path, monkeypatch, 'recoverable', 0)
    safety.close()
    # Crash can happen after opening memory and before the queued OPEN fsync.
    safety.marker.write_text(json.dumps({'state':'ARMED',
        'started_at':(inputs.now-timedelta(days=1)).isoformat()}))
    from tests.test_engine import make_engine
    engine, _, journal = make_engine(tmp_path, settings=runner.settings)
    runner.engine, runner.risk, runner.journal = engine, engine.risk, journal
    runner.store, runner.alerts, runner.analyzer = journal.store, engine.alerts, engine.analyzer
    restarted = LiveSafety(runner)
    try:
        assert restarted.startup_blocks, {'startup_blocks': restarted.startup_blocks,
                                         'prior_session':restarted.prior_session}
    finally:
        restarted.close()


@pytest.mark.parametrize('policy', ['strict','recoverable'])
def test_pr01_wait_for_terminal_withdrawal_not_for_delivery(tmp_path, monkeypatch, policy):
    runner, safety, sent, inputs = flat_runner(tmp_path, monkeypatch, policy, 0)
    box, gate = runner.alerts, threading.Event()
    # Exercise refused late persistence directly; engine health would block an already faulted lane.
    original = box._persist
    box.io.call(lambda: gate.wait(10), .01, False)
    try:
        box._dispatch_local.entry = True
        assert box._dispatch('ENTRY CALL SETUP - local fixture','paper only') is False
        key = box._dispatch_local.entry_key
        box._withdraw_or_correct(key)
        gate.set()
        eventually(lambda: any(r['id']==key and r['state']=='WITHDRAWN' for r in records(box.root)))
        assert box.io.call(lambda: True, 2, False, critical=True) is True
        time.sleep(.3)
        assert sent == []
    finally:
        gate.set()
        safety.close()


def test_new_runtime_functions_are_candidate_sources():
    import inspect
    from app.engine.analysis_engine import AnalysisEngine
    assert 'engine_stabilization_codex_final_audit_2026-10-22' in inspect.getfile(AnalysisEngine)
    assert 'release_entry' in inspect.getsource(AnalysisEngine._commit_entry)


def test_actual_engine_kill_before_position_fsync_is_blocked_next_day(tmp_path, monkeypatch):
    import subprocess
    import sys
    from pathlib import Path
    from tests.test_engine import make_engine, settings_for
    from app.engine.runner import Runner
    from app.market_data.models import FeedState
    from types import SimpleNamespace as NS
    from datetime import datetime
    child_code = '''
import json,sys,threading,time
from pathlib import Path
import pytest
from tests.test_engine_stabilization import flat_runner
from tests.test_oct21_incident_safety import eventually
root=Path(sys.argv[1]); mp=pytest.MonkeyPatch()
r,s,sent,inputs=flat_runner(root,mp,'recoverable',0)
gate=threading.Event()
r.journal.target.write_paper_trade=lambda p: gate.wait(600)
out=r.engine.run_cycle(inputs)
eventually(lambda: bool(sent))
(root/'ready.json').write_text(json.dumps({'decision':str(out.decision),'now':inputs.now.isoformat(),
 'position_id':r.engine.position.position_id,'disk_rows':len(r.journal.target.store.read('position_state.csv'))}))
time.sleep(600)
'''
    child = subprocess.Popen([sys.executable,'-c',child_code,str(tmp_path)],
                             cwd=Path(__file__).resolve().parents[1],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    try:
        eventually(lambda: (tmp_path/'ready.json').exists(),timeout=15)
        before=json.loads((tmp_path/'ready.json').read_text())
        assert before['decision']=='BUY_CALL_ALERT' and before['disk_rows']==0
        child.kill(); child.wait(10)
    finally:
        if child.poll() is None: child.kill(); child.wait(10)
    now=datetime.fromisoformat(before['now'])+timedelta(days=1)
    engine,_,journal=make_engine(tmp_path,settings=replace(settings_for(tmp_path),paper_entry_policy='recoverable'))
    r=Runner(engine.settings)
    r.engine,r.risk,r.journal=engine,engine.risk,journal
    r.store,r.alerts,r.analyzer=journal.store,engine.alerts,engine.analyzer
    r.feed=NS(state=FeedState.CONNECTED)
    monkeypatch.setattr('app.engine.live_safety.now_ist',lambda:now)
    monkeypatch.setattr('app.engine.runner.now_ist',lambda:now)
    restarted=LiveSafety(r)
    try:
        assert restarted.startup_blocks, {'killed_engine':before,'startup_blocks':restarted.startup_blocks}
    finally:
        restarted.close()


def test_recoverable_120_second_stalls_with_production_risk_interval(tmp_path, monkeypatch):
    from pathlib import Path
    from types import SimpleNamespace as NS
    from tests.test_oct21_incident_safety import live_runner
    from tests.test_engine_stabilization import email
    from app.market_data.models import AIDecision
    from app.alerts.base import DeliveryResult
    runner,now,quotes=live_runner(tmp_path,monkeypatch)
    runner.settings=replace(runner.settings,paper_entry_policy='recoverable')
    position=runner.engine.position
    durations={}
    def delayed(name,result):
        start=time.monotonic(); time.sleep(120); durations[name]=time.monotonic()-start
        return result
    runner.alerts.notifiers=[email(lambda *_:delayed('email',DeliveryResult('email',True,1)))]
    runner.analyzer=NS(available=lambda:True,analyse=lambda *_:delayed('ai',AIDecision(available=True,raw_valid=True)))
    safety=LiveSafety(runner,interval=.2)
    runner.analyzer.timeout=.05
    start=time.monotonic(); base=now[0]; requested=None; latency=None
    try:
        assert runner.alerts.notify('OPS synthetic 120s drill','no external transport')
        assert not runner.analyzer.analyse(None,None).available
        assert runner.journal.lane.call(lambda:delayed('storage',True),.02,False) is False
        while time.monotonic()-start<121:
            elapsed=time.monotonic()-start; now[0]=base+timedelta(seconds=elapsed)
            if elapsed>=100 and requested is None: requested=time.monotonic()
            quotes(position.plan.stop-10 if requested else position.entry_spot,
                   1 if requested else position.entry_premium)
            if requested and latency is None and runner.engine.position is None: latency=time.monotonic()-requested
            time.sleep(.05)
        assert len(durations)==3 and min(durations.values())>=120
        assert latency is not None and latency<2
        assert safety.stop_evaluations>250 and safety.max_interval<2
        assert len(runner.engine.closed_positions)==1
        # Independent risk checks continue despite all three in-flight operations.
        report={'interval':.2,'ai_caller_timeout':.05,'injected_durations':durations,
                'stop_detection_seconds':latency,'max_gap_seconds':safety.max_interval,
                'stop_evaluations':safety.stop_evaluations,'checks':safety.checked,
                'status':safety.status(),'closed_positions':len(runner.engine.closed_positions)}
        (Path(__file__).resolve().parents[2]/'independent-recoverable-120s.json').write_text(json.dumps(report,indent=1))
    finally:
        safety.close()


@pytest.mark.parametrize('answer', ['approved','veto','timeout','stale'])
def test_required_ai_and_remote_intent_combined_live_gate(tmp_path, monkeypatch, answer):
    from app.config.settings import AIConfig
    from app.market_data.models import AIDecision, AIDecisionKind, Confidence
    from types import SimpleNamespace as NS
    r,s,sent,inputs=flat_runner(tmp_path,monkeypatch,'recoverable',0)
    config=replace(r.settings,ai=AIConfig(enabled=True,required=True,provider='openai',openai_api_key='synthetic-not-a-credential'))
    r.settings=r.engine.settings=r.risk.settings=r.alerts.settings=config
    gate=threading.Event()
    def review(*_):
        if answer=='timeout': gate.wait(10)
        if answer=='stale':
            monkeypatch.setattr('app.engine.live_safety.now_ist',lambda:inputs.now+timedelta(seconds=40))
        return AIDecision(decision=AIDecisionKind.NO_TRADE if answer=='veto' else AIDecisionKind.CALL_SETUP,
                          confidence=Confidence.HIGH,available=True,raw_valid=True)
    r.analyzer.target=NS(available=lambda:True,analyse=review)
    r.analyzer.timeout=.05
    try:
        result=r.engine.run_cycle(inputs)
        if answer=='approved':
            assert result.decision is Decision.BUY_CALL_ALERT,result.notes
            assert r.engine.position is not None
            eventually(lambda: bool(sent))
            assert not r.journal.unresolved()
        else:
            assert r.engine.position is None,result.notes
            gate.set()
            eventually(r.analyzer.lane.idle)
            time.sleep(.2)
            assert r.engine.position is None and not sent
    finally:
        gate.set(); s.close()


def test_reconciled_exit_keeps_trade_reporting_consistent(tmp_path):
    from app.storage.bounded_journal import BoundedJournal
    from tests.test_engine import make_engine, inputs_for, uptrend_candles
    engine,_,raw=make_engine(tmp_path)
    result=engine.run_cycle(inputs_for(uptrend_candles()))
    position=engine.position
    journal=BoundedJournal(raw); engine.journal=journal
    original=raw.write_paper_trade
    raw.write_paper_trade=lambda p:False
    engine.monitor_price(result.snapshot.timestamp,position.plan.stop-10,1)
    raw.write_paper_trade=original
    journal.close(3)
    states=raw.store.read('position_state.csv')
    assert json.loads(states[-1]['state_json'])['position']['is_open'] is False
    assert journal.unresolved()==[]
    trades=raw.store.read('paper_trades.csv')
    assert trades[-1]['status']=='CLOSED', {'durable_state':'CLOSED','trade_report':trades[-1]['status']}
