"""Offline fault injection for the Oct 15 operational failures. No real sends."""
import csv
import json
import threading
import time
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace

import pytest

from app.analysis.ai_analyzer import LLMAnalyzer
from app.alerts.base import DeliveryResult
from app.alerts.manager import AlertManager
from app.broker.websocket_feed import MarketFeed
from app.config.settings import Settings
from app.market_data.models import Candidate
from app.reports import daily_report
from app.utils.runtime_status import HeartbeatWriter
from scripts import claude_desk_state as desk
from scripts import claude_paper_guard as guard
from scripts import send_claude_report as sender
from tests.test_ai import ACTIVE_AI, signal, snapshot, valid_json
from tests.test_storage import store_for


class RateLimitError(Exception):
    code = 'rate_limit_exceeded'


def eventually(predicate):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(.005)
    assert predicate()


def test_rate_limit_cools_down_then_recovers_without_restart():
    clock, calls = [100.0], []
    def transport(*args):
        calls.append(1)
        if len(calls) == 1:
            raise RateLimitError('sensitive provider body')
        return valid_json()
    ai = LLMAnalyzer(ACTIVE_AI, transport, clock=lambda: clock[0])
    assert not ai.analyse(snapshot(), signal()).raw_valid
    assert ai.status()['state'] == 'COOLDOWN'
    assert ai.status()['error_category'] == 'RATE_LIMIT'
    assert 'sensitive' not in json.dumps(ai.status())
    assert not ai.analyse(snapshot(), signal()).available and len(calls) == 1
    clock[0] += 60
    assert ai.status()['state'] == 'PROBE_READY'
    assert ai.analyse(snapshot(), signal()).raw_valid
    assert ai.status()['state'] == 'READY' and ai.calls_today == 2


def test_generic_failures_recover_after_three_instead_of_permanent_disable():
    clock = [0.0]
    ai = LLMAnalyzer(ACTIVE_AI, lambda *a: (_ for _ in ()).throw(TimeoutError()), clock=lambda: clock[0])
    for _ in range(3):
        ai.analyse(snapshot(), signal())
    assert not ai.available()
    clock[0] = 240
    assert ai.available()
    ai._transport = lambda *a: valid_json()
    assert ai.analyse(snapshot(), signal()).raw_valid


def test_quota_is_detected_only_on_machine_code_probed_every_15_minutes_and_budget_still_applies():
    """5 Nov: QUOTA no longer halts for the day; the owner can add credit mid-session.
    OpenAI's newer code credit_balance_exhausted (type insufficient_quota) is QUOTA too."""
    clock = [0.0]
    error = RateLimitError('never infer quota from this message')
    error.code = 'insufficient_quota'
    ai = LLMAnalyzer(ACTIVE_AI, lambda *a: (_ for _ in ()).throw(error), clock=lambda: clock[0])
    ai.analyse(snapshot(), signal())
    status = ai.status()
    assert status['error_category'] == 'QUOTA' and status['state'] == 'COOLDOWN'
    assert status['retry_in_seconds'] == 900 and not ai.available()
    clock[0] = 899
    assert not ai.available()
    clock[0] = 900
    assert ai.available()                                   # probe allowed
    ai.analyse(snapshot(), signal())
    assert ai.status()['retry_in_seconds'] == 900           # still empty: next probe in 15 minutes
    clock[0] += 900
    ai._transport = lambda *a: valid_json()                 # credit added
    assert ai.analyse(snapshot(), signal()).raw_valid and ai.status()['state'] == 'READY'
    exhausted = RateLimitError('message ignored')
    exhausted.code, exhausted.type = 'credit_balance_exhausted', 'insufficient_quota'
    ai = LLMAnalyzer(ACTIVE_AI, lambda *a: (_ for _ in ()).throw(exhausted), clock=lambda: clock[0])
    ai.analyse(snapshot(), signal())
    assert ai.status()['error_category'] == 'QUOTA'
    by_type = RateLimitError('message ignored')
    by_type.type = 'insufficient_quota'
    ai = LLMAnalyzer(ACTIVE_AI, lambda *a: (_ for _ in ()).throw(by_type), clock=lambda: clock[0])
    ai.analyse(snapshot(), signal())
    assert ai.status()['error_category'] == 'QUOTA'
    ai = LLMAnalyzer(ACTIVE_AI, lambda *a: (_ for _ in ()).throw(RateLimitError()), clock=lambda: clock[0])
    ai.analyse(snapshot(), signal())
    assert ai.status()['error_category'] == 'RATE_LIMIT'    # plain throttling is not quota
    AuthenticationError = type('AuthenticationError', (Exception,), {})
    ai = LLMAnalyzer(ACTIVE_AI, lambda *a: (_ for _ in ()).throw(AuthenticationError()), clock=lambda: clock[0])
    ai.analyse(snapshot(), signal())
    clock[0] += 10000
    assert ai.status()['state'] == 'HALTED' and not ai.available()   # a rejected key still halts
    ai = LLMAnalyzer(replace(ACTIVE_AI, max_calls_per_day=1), lambda *a: (_ for _ in ()).throw(RateLimitError()), clock=lambda: clock[0])
    ai.analyse(snapshot(), signal())
    clock[0] += 10000
    assert ai.status()['state'] == 'BUDGET_EXHAUSTED' and not ai.available()


def test_repeated_probes_back_off_but_are_bounded():
    clock = [0.0]
    ai = LLMAnalyzer(replace(ACTIVE_AI, max_calls_per_day=100), lambda *a: (_ for _ in ()).throw(RateLimitError()), clock=lambda: clock[0])
    for delay in (60, 120, 240, 480, 900, 900):
        ai.analyse(snapshot(), signal())
        assert ai.status()['retry_in_seconds'] == delay
        clock[0] += delay


def test_diagnostics_throttled_but_candidates_and_recovery_not_skipped():
    clock = [0.0]
    ai = LLMAnalyzer(ACTIVE_AI, lambda *a: valid_json(), clock=lambda: clock[0])
    ai.analyse(snapshot(), signal(Candidate.NO_TRADE))
    assert ai.analyse(snapshot(), signal(Candidate.NO_TRADE)).error == 'DIAGNOSTIC_THROTTLED'
    assert ai.calls_today == 1
    assert ai.analyse(snapshot(), signal()).raw_valid
    clock[0] += 900
    assert ai.analyse(snapshot(), signal(Candidate.NO_TRADE)).raw_valid


def test_heartbeat_is_bounded_coalesces_and_drains_final_status(tmp_path):
    entered, release = threading.Event(), threading.Event()
    clock, written = [0.0], []
    def write(path, payload):
        if not written:
            entered.set()
            assert release.wait(3)
        written.append(payload)
    writer = HeartbeatWriter(tmp_path / 'status.json', writer=write, clock=lambda: clock[0])
    try:
        assert writer.submit({'running': True, 'sequence': 1})
        assert entered.wait(2)
        writer.submit({'running': True, 'sequence': 2})
        writer.submit({'running': False, 'sequence': 3})
        assert writer.status()['coalesced'] == 1
        clock[0] = 31
        assert not writer.status()['healthy']
        assert not writer.close(timeout=.001)
        assert not writer.submit({})
    finally:
        release.set()
        assert writer.close()
    assert [row['sequence'] for row in written] == [1, 3]
    assert written[-1]['running'] is False


def test_heartbeat_io_failure_blocks_health_then_recovers(tmp_path):
    calls = []
    def write(path, payload):
        calls.append(1)
        if len(calls) == 1:
            raise PermissionError('secret path information')
    writer = HeartbeatWriter(tmp_path / 'status.json', writer=write)
    try:
        writer.submit({})
        eventually(lambda: writer.status()['last_error'] == 'PermissionError')
        assert not writer.status()['healthy']
        writer.submit({})
        eventually(lambda: len(calls) == 2 and writer.status()['healthy'])
    finally:
        assert writer.close()


def test_subscription_stalls_do_not_create_unbounded_workers():
    gate, release, calls = threading.BoundedSemaphore(1), threading.Event(), []
    def send():
        calls.append(1)
        release.wait(3)
    try:
        assert MarketFeed._send_bounded(send, timeout=.02, gate=gate) == 'TIMEOUT'
        for _ in range(10):
            assert MarketFeed._send_bounded(send, timeout=.02, gate=gate) == 'BUSY'
        assert len(calls) == 1
    finally:
        release.set()
    eventually(lambda: MarketFeed._send_bounded(lambda: None, gate=gate) == 'OK')


def test_header_cache_detects_external_replacement(tmp_path, monkeypatch):
    store = store_for(tmp_path)
    assert store.ensure_ready()
    assert store.append_one('system_events.csv', ('t', 'INFO', 'test', 'x', ''))
    original, calls = store._verify_header, []
    def verify(*args):
        calls.append(1)
        return original(*args)
    monkeypatch.setattr(store, '_verify_header', verify)
    assert store.append_one('system_events.csv', ('t', 'INFO', 'test', 'x', ''))
    assert not calls
    store.path('system_events.csv').write_text('incompatible,header\n', encoding='utf-8')
    assert not store.append_one('system_events.csv', ('t', 'INFO', 'test', 'x', ''))
    assert len(calls) == 1


def test_alert_provenance_is_per_dispatch_and_per_thread():
    channel = SimpleNamespace(name='email', configured=lambda: True,
                              send=lambda subject, body: DeliveryResult('email', subject == 'ok', 1))
    manager = AlertManager(Settings(), [channel])
    manager.notify('ok', '')
    assert len(manager.last_deliveries) == 1 and manager.last_deliveries[0].delivered
    thread_result = []
    def other():
        manager.notify('fail', '')
        thread_result.extend(manager.last_deliveries)
    thread = threading.Thread(target=other)
    thread.start()
    thread.join()
    assert not thread_result[0].delivered
    assert manager.last_deliveries[0].delivered
    manager.notify('ok', '')
    assert len(manager.last_deliveries) == 1 and len(manager.deliveries) == 3


def test_summary_separates_final_decisions_from_absence_of_candidates():
    signals = [dict(candle_start=str(i), candidate=c, final_decision=d) for i, (c, d) in enumerate([
        ('CALL_CANDIDATE', 'NO_TRADE'), ('NO_TRADE', 'HOLD'), ('NO_TRADE', 'EXIT_ALERT'), ('NO_TRADE', 'NO_TRADE')])]
    store = SimpleNamespace(day=datetime(2026, 10, 15).date(), read=lambda name: signals if name == 'signals.csv' else [])
    summary = daily_report.build(Settings(), store)
    assert summary.no_trade_decisions == 2 and summary.no_candidate_cycles == 3
    assert summary.analysis_cycles == 4


def write_csv(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('w', newline='', encoding='utf-8') as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def seed_desk(root, *, closed='true', low=22980, high=23110):
    day = root / '2026-10-15'
    write_csv(day / 'claude_paper.csv', [dict(recorded_at_ist='13:25', action='ENTRY', direction='LONG',
                                            entry=23027.8, stop=22990, target=23100)])
    write_csv(day / 'candles_5m.csv', [dict(timestamp='2026-10-15T13:30:00+05:30', instrument_key='NSE_INDEX|Nifty 50',
                                          interval_minutes='5', high=high, low=low, close=23000, closed=closed)])
    return day


def test_desk_stop_touch_precedes_target_but_is_never_a_fill(tmp_path):
    seed_desk(tmp_path)
    status = desk.audit('2026-10-15', root=tmp_path, now=datetime(2026, 10, 15, 13, 35, tzinfo=desk.IST))
    assert status['state'] == 'EXIT_REVIEW_REQUIRED'
    assert status['exit_evidence']['reason'] == 'STOP_TOUCH'
    assert status['exit_evidence']['both_touched']
    assert status['exit_evidence']['fill_price'] is None


@pytest.mark.parametrize('closed,hour,minute', [('false', 13, 35), ('true', 13, 34)])
def test_desk_never_checks_unclosed_or_future_bars(tmp_path, closed, hour, minute):
    seed_desk(tmp_path, closed=closed)
    status = desk.audit('2026-10-15', root=tmp_path, now=datetime(2026, 10, 15, hour, minute, tzinfo=desk.IST))
    assert status['state'] == 'OPEN' and status['data_status'] == 'MISSING'


def test_desk_stale_data_and_overlapping_entry_rejected(tmp_path, monkeypatch):
    seed_desk(tmp_path, low=22995, high=23050)
    status = desk.audit('2026-10-15', root=tmp_path, now=datetime(2026, 10, 15, 14, 0, tzinfo=desk.IST))
    assert status['data_status'] == 'STALE'
    monkeypatch.setattr(guard, 'DATA', tmp_path)
    ok, reasons = guard.check_entry('2026-10-15', '14:00', 'LONG', 23000, 22980, 23050)
    assert not ok and any('reconciled' in r for r in reasons)


@pytest.mark.parametrize('stamp,price', [('9:5', 23000), ('08:00', 23000), ('10:00', float('nan')), ('10:00', float('inf'))])
def test_desk_rejects_malformed_entry(tmp_path, monkeypatch, stamp, price):
    monkeypatch.setattr(guard, 'DATA', tmp_path)
    assert not guard.check_entry('2026-10-15', stamp, 'LONG', price, 22980, 23050)[0]


def test_sender_refuses_unreconciled_desk_and_appends_state_when_valid(tmp_path, monkeypatch):
    day = seed_desk(tmp_path)
    body = day / 'claude_report_1335.txt'
    body.write_text('HOLD', encoding='utf-8')
    monkeypatch.setattr(sender, 'audit_desk', lambda day: {'state': 'EXIT_REVIEW_REQUIRED', 'data_status': 'AVAILABLE'})
    with pytest.raises(ValueError, match='reconciliation'):
        sender.checked_body(body)
    monkeypatch.setattr(sender, 'audit_desk', lambda day: {'state': 'FLAT', 'data_status': 'AVAILABLE'})
    assert 'DESK STATE CHECK' in sender.checked_body(body)
    with pytest.raises(ValueError, match='disagrees'):
        sender.checked_body(body, 'CLAUDE PAPER | HOLD')


def test_feed_shutdown_is_incomplete_while_a_send_worker_is_stuck():
    feed = MarketFeed(Settings(), client=None)
    feed._send_gate.acquire()
    try:
        assert feed.stop(timeout=.01) is False
    finally:
        feed._send_gate.release()
    assert feed.close() is True


def test_custom_notifier_failure_is_attributed_and_redacted():
    def fail(*args):
        raise RuntimeError('private failure body')
    channel = SimpleNamespace(name='email', configured=lambda: True, send=fail)
    manager = AlertManager(Settings(), [channel])
    assert not manager.notify('test', '')
    assert manager.last_deliveries == [DeliveryResult('email', False, 1, 'RuntimeError')]


def test_winning_trade_size_note_does_not_describe_a_loss():
    from app.reports.postmortem import _causes
    trade = SimpleNamespace(net=3503.78, lots=2, first_move='FAVOUR', after_exit={}, entry_context={}, shadow_context={})
    causes = _causes(trade)
    assert any('P&L magnitude' in c for c in causes)
    assert not any('loss size' in c for c in causes)


def test_empty_corrupt_ledger_is_not_treated_as_flat(tmp_path, monkeypatch):
    day = seed_desk(tmp_path)
    (day / 'claude_paper.csv').write_text('wrong,header\n', encoding='utf-8')
    monkeypatch.setattr(guard, 'DATA', tmp_path)
    assert not guard.check_entry('2026-10-15', '14:00', 'LONG', 23000, 22980, 23050)[0]
    assert desk.audit('2026-10-15', root=tmp_path)['state'] == 'INVALID'


def test_missing_desk_bars_are_incomplete_not_permission_to_hold(tmp_path):
    day = seed_desk(tmp_path, low=22995, high=23050)
    path = day / 'candles_5m.csv'
    path.write_text(path.read_text().replace('13:30:00', '13:40:00'), encoding='utf-8')
    status = desk.audit('2026-10-15', root=tmp_path, now=datetime(2026, 10, 15, 13, 45, tzinfo=desk.IST))
    assert status['state'] == 'OPEN' and status['data_status'] == 'INCOMPLETE'


def test_heartbeat_failure_is_logged_once_with_the_bad_field(tmp_path, caplog):
    import logging
    import time as _time
    from app.utils.runtime_status import HeartbeatWriter, unserialisable_paths

    assert unserialisable_paths({"a": {"b": float("nan")}, "c": [1, object()]}) == ["$.a.b=nan", "$.c[1]:object"]
    caplog.set_level(logging.ERROR, logger="nifty.heartbeat")
    writer = HeartbeatWriter(tmp_path / "runtime_status.json")
    for _ in range(3):
        writer.submit({"gift": {"change": float("nan")}})
        _time.sleep(0.05)
    writer.close()
    errors = [r.getMessage() for r in caplog.records if r.name == "nifty.heartbeat"]
    assert len(errors) == 1 and "$.gift.change=nan" in errors[0]
    assert writer.status()["healthy"] is False


def test_heartbeat_accepts_real_feed_health_datetimes(tmp_path):
    import json as _json
    from datetime import datetime as _dt
    import pytest as _pytest
    from app.utils.runtime_status import write_status
    from app.utils.time_utils import IST

    path = tmp_path / "runtime_status.json"
    stamp = _dt(2026, 10, 16, 9, 5, tzinfo=IST)
    write_status(path, {"feed_diagnostics": {"connected_at": stamp, "last_frame_at": stamp, "last_tick_at": None}})
    assert _json.loads(path.read_text(encoding="utf-8"))["feed_diagnostics"]["connected_at"] == stamp.isoformat()
    with _pytest.raises(ValueError):
        write_status(path, {"x": float("nan")})          # NaN still fails closed
    with _pytest.raises(TypeError):
        write_status(path, {"x": object()})
