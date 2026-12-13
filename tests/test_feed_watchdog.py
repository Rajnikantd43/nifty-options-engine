"""Half-open feed handling: silent sockets are aborted, sends never hold the caller."""

import threading
import time
from datetime import timedelta

from app.broker import websocket_feed as wf
from app.config.settings import Settings
from app.utils.time_utils import now_ist


class FakeInner:
    def __init__(self):
        self.aborted = 0

    def abort(self):
        self.aborted += 1


class FakeApp:
    def __init__(self):
        self.sock = FakeInner()


def connected_feed(silent_for):
    feed = wf.MarketFeed(Settings(), client=None)
    feed._socket = FakeApp()
    feed._connected.set()
    now = now_ist()
    feed._last_frame_at = now - timedelta(seconds=silent_for)
    return feed, now


def test_a_silent_connected_socket_is_aborted_once_per_spacing_window():
    feed, now = connected_feed(silent_for=wf.SILENT_RECONNECT_SECONDS + 5)
    assert feed.check_silence(now) is True and feed._socket.sock.aborted == 1
    assert feed.check_silence(now + timedelta(seconds=10)) is False          # spacing
    assert feed.check_silence(now + timedelta(seconds=wf.MIN_ABORT_SPACING_SECONDS + 1)) is True
    assert feed.health()["silent_aborts"] == 2


def test_a_flowing_or_disconnected_feed_is_left_alone():
    feed, now = connected_feed(silent_for=3)
    assert feed.check_silence(now) is False and feed._socket.sock.aborted == 0
    feed, now = connected_feed(silent_for=600)
    feed._connected.clear()
    assert feed.check_silence(now) is False


def test_a_blocked_send_returns_timeout_without_holding_the_caller():
    release = threading.Event()
    started = time.monotonic()
    outcome = wf.MarketFeed._send_bounded(lambda: release.wait(10), timeout=0.2)
    release.set()
    assert outcome == "TIMEOUT" and time.monotonic() - started < 2
    assert wf.MarketFeed._send_bounded(lambda: None) == "OK"
    assert wf.MarketFeed._send_bounded(lambda: (_ for _ in ()).throw(OSError())) == "OSError"


def test_a_silent_main_loop_dumps_all_thread_stacks_once(tmp_path):
    from types import SimpleNamespace
    from app.engine.runner import Runner

    storage = SimpleNamespace(log_path=lambda: tmp_path)
    fake = SimpleNamespace(stop_event=threading.Event(), settings=SimpleNamespace(storage=storage),
                           LOOP_STALL_SECONDS=0.1, LOOP_WATCH_INTERVAL=0.05)
    Runner._start_loop_watchdog(fake)
    time.sleep(0.6)                                   # the loop never reports in
    fake.stop_event.set()
    dumps = list(tmp_path.glob("stall-*.log"))
    assert len(dumps) == 1
    text = dumps[0].read_text(encoding="utf-8")
    assert "Main loop silent" in text and "Thread" in text      # faulthandler's all-thread dump


def test_feed_callback_and_timestamp_faults_are_observable(monkeypatch):
    from app.market_data.models import Tick
    feed, now = connected_feed(silent_for=0)
    monkeypatch.setattr(wf, "now_ist", lambda: now)
    monkeypatch.setattr(wf, "decode_feed_response", lambda _: {})
    monkeypatch.setattr(wf, "segment_statuses", lambda _: {})
    ticks = [Tick("future", now + timedelta(seconds=6), 100)]
    monkeypatch.setattr(wf, "ticks_from_response", lambda *_: ticks)
    feed._handle_message(None, b"synthetic")
    ticks[0] = Tick("future", now - timedelta(seconds=31), 99)
    feed._handle_message(None, b"synthetic")
    # 0.2 s, not 0.06 s: time.monotonic() on Windows ticks every 15.6 ms, so a 0.06 s
    # sleep measured 0.046-0.047 s in 25/200 trials (below the 0.05 s threshold). 21 Oct.
    feed._safe(lambda: time.sleep(.2))
    feed._handle_error(None, ConnectionAbortedError())
    health = feed.health()
    assert health["future_tick_count"] == health["out_of_order_tick_count"] == 1
    assert health["tick_lag_max_seconds"] == 31
    assert health["callback_slow_count"] == 1 and health["callback_max_seconds"] >= .05
    assert health["socket_errors_by_type"] == {"ConnectionAbortedError": 1}
