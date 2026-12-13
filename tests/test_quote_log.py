"""Quote observability log (research copy, 18 Nov 2026): record-only, never changes ticks or decisions."""
import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from app.config.settings import Settings, StorageConfig
from app.market_data import quote_log as ql
from app.market_data.market_state import MarketState
from app.market_data.models import Tick
from app.market_data.normalize import tick_from_feed
from app.utils.time_utils import IST

ROOT = Path(__file__).resolve().parents[1]
T0 = datetime(2026, 11, 18, 10, 30, 0, tzinfo=IST)
OPT = "NSE_FO|64455"


def tick(recv=T0, ltt=T0 - timedelta(seconds=1), bid=174.0, ask=174.4, ltp=174.2, key=OPT):
    return Tick(instrument_key=key, timestamp=ltt, last_price=ltp, bid_price=bid, ask_price=ask,
                bid_qty=65, ask_qty=130, received_at=recv, exchange_ltt=ltt)


def lines(tmp_path, day="2026-11-18"):
    path = tmp_path / day / ql.FILE
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def make(tmp_path, folder=True):
    if folder:
        (tmp_path / "2026-11-18").mkdir(parents=True, exist_ok=True)
    log = ql.QuoteLog(tmp_path, stale_seconds=20.0)
    log._ensure_thread = lambda: None                      # tests drain synchronously
    return log


# ------------------------------------------------------------------ normalisation
def test_feed_frame_keeps_receive_time_separate_from_last_trade_time():
    ltt_ms = int((T0 - timedelta(seconds=30)).timestamp() * 1000)
    # app/broker/proto_decode.py decodes int64 `ltt` to an int (as in production frames)
    feed = {"fullFeed": {"marketFF": {"ltpc": {"ltp": 174.2, "ltt": ltt_ms},
                                      "marketLevel": {"bidAskQuote": [{"bidP": 174.0, "askP": 174.4, "bidQ": 65, "askQ": 130}]}}}}
    t = tick_from_feed(OPT, feed, received_at=T0)
    assert t.received_at == T0 and (T0 - t.timestamp).total_seconds() == pytest.approx(30, abs=0.01)
    assert (t.bid_price, t.ask_price, t.last_price) == (174.0, 174.4, 174.2)


def test_missing_receive_time_is_never_invented():
    feed = {"ltpc": {"ltp": 100.0}}
    t = tick_from_feed(OPT, feed)                          # no received_at supplied
    assert t.received_at is None
    r = ql.record(t, None, 20.0)
    assert r["recv"] is None and r["ltt_age_s"] is None and r["fresh_by_ltt"] is None


def test_missing_exchange_ltt_is_logged_as_missing_not_as_a_fresh_trade():
    """Codex: the normaliser's receive-time fallback must never be reported as a trade time."""
    t = tick_from_feed(OPT, {"ltpc": {"ltp": 100.0}}, received_at=T0)
    assert t.timestamp == T0 and t.exchange_ltt is None        # trading fallback unchanged
    r = ql.record(t, None, 20.0)
    assert r["ltt"] is None and r["ltt_missing"] is True
    assert r["ltt_age_s"] is None and r["fresh_by_ltt"] is None
    assert r["fresh_as_engine"] is True                          # what the engine's check would say


# ------------------------------------------------------------------ records
def test_stale_last_trade_with_a_fresh_quote_is_flagged():
    """The case the audit found: the quote arrives now, the last trade is 45 s old."""
    r = ql.record(tick(ltt=T0 - timedelta(seconds=45)), None, 20.0)
    assert r["ltt_age_s"] == 45.0 and r["fresh_by_ltt"] is False
    assert r["recv"].startswith("2026-11-18T10:30:00") and r["bid"] == 174.0


def test_unchanged_quote_and_update_gap():
    first = tick()
    second = tick(recv=T0 + timedelta(seconds=1.4))
    third = tick(recv=T0 + timedelta(seconds=2.0), bid=174.5)
    assert ql.record(first, None, 20)["unchanged"] is None
    r2 = ql.record(second, first, 20)
    assert r2["unchanged"] is True and r2["since_prev_s"] == 1.4
    assert ql.record(third, second, 20)["unchanged"] is False


@pytest.mark.parametrize("bid,ask,ltp,exit_,entry", [
    (174.0, 174.4, 174.2, ("bid", 174.0), ("ask", 174.4)),
    (None, 174.4, 174.2, ("ltp", 174.2), ("ask", 174.4)),      # exit falls back to LTP
    (174.0, None, 174.2, ("bid", 174.0), ("ltp", 174.2)),      # entry falls back to LTP
    (0.0, 0.0, 174.2, ("ltp", 174.2), ("ltp", 174.2)),          # zero quotes are not prices
])
def test_fallback_pricing_is_labelled(bid, ask, ltp, exit_, entry):
    r = ql.record(tick(bid=bid, ask=ask, ltp=ltp), None, 20)
    assert (r["exit_source"], r["exit_price"]) == exit_
    assert (r["entry_source"], r["entry_price"]) == entry


def test_source_rules_still_mirror_the_engine():
    """If the engine's pricing rule changes, this fails so the log's labels are revisited."""
    runner = (ROOT / "app" / "engine" / "runner.py").read_text(encoding="utf-8")
    assert "premium = option.bid_price if option.bid_price and option.bid_price > 0 else option.last_price" in runner
    paper = (ROOT / "app" / "positions" / "paper_position.py").read_text(encoding="utf-8")
    assert "if contract.ask_price is not None and contract.ask_price > 0:\n        return contract.ask_price" in paper


# ------------------------------------------------------------------ writer
def test_writes_only_nse_fo_into_an_existing_day_folder(tmp_path):
    log = make(tmp_path)
    log.observe(tick())
    log.observe(tick(key="NSE_INDEX|Nifty 50"))
    log.drain()
    rows = lines(tmp_path)
    assert len(rows) == 1 and rows[0]["instrument"] == OPT


def test_never_creates_a_day_folder(tmp_path):
    log = make(tmp_path, folder=False)
    log.observe(tick())
    log.drain()
    assert not (tmp_path / "2026-11-18").exists() and log.no_folder == 1


def test_a_full_queue_drops_without_raising(tmp_path, monkeypatch):
    monkeypatch.setattr(ql, "QUEUE_MAX", 2)
    log = make(tmp_path)
    log.queue = __import__("queue").Queue(maxsize=2)
    for i in range(5):
        log.observe(tick(recv=T0 + timedelta(seconds=i)))
    assert log.dropped == 3


def test_write_errors_never_raise(tmp_path, monkeypatch):
    log = make(tmp_path)
    log.observe(tick())
    import builtins
    real = builtins.open
    monkeypatch.setattr(builtins, "open", lambda p, *a, **k: (_ for _ in ()).throw(PermissionError("locked"))
                        if str(p).endswith(ql.FILE) else real(p, *a, **k))
    log.drain()
    assert log.failed == 1


def test_a_broken_tick_is_counted_not_raised(tmp_path):
    log = make(tmp_path)
    log.observe(object())                                   # no attributes at all
    assert log.failed == 1


def test_health_reports_a_complete_feed_stall(tmp_path):
    """Codex: health is written by the writer on a timer, so silence ages grow with NO new ticks."""
    now = {"t": 0.0}
    log = ql.QuoteLog(tmp_path, clock=lambda: now["t"])
    log._ensure_thread = lambda: None
    (tmp_path / "2026-11-18").mkdir()
    log.observe(tick())                                         # last quote at 10:30:00
    for minutes in (1, 2, 3):                                   # then nothing arrives
        now["t"] = 60.0 * minutes
        log.health_due(T0 + timedelta(minutes=minutes))
    log.drain()
    ages = [r["seconds_since_update"][OPT] for r in health_lines(tmp_path)]
    assert ages == [60.0, 120.0, 180.0]


def health_lines(tmp_path, day="2026-11-18"):
    path = tmp_path / day / ql.HEALTH_FILE
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def test_cap_exhaustion_stays_visible_in_health(tmp_path, monkeypatch):
    """Release gate: with the quote file at its cap, the health line still records the loss."""
    monkeypatch.setattr(ql, "DAY_BYTES_MAX", 10)
    now = {"t": 0.0}
    log = ql.QuoteLog(tmp_path, clock=lambda: now["t"])
    log._ensure_thread = lambda: None
    (tmp_path / "2026-11-18").mkdir()
    log.observe(tick())
    log.drain()                                                  # quote line capped
    now["t"] = 61.0
    log.health_due(T0 + timedelta(minutes=1))
    log.drain()
    assert not (tmp_path / "2026-11-18" / ql.FILE).exists()
    assert health_lines(tmp_path)[-1]["capped"] == 1


def test_writer_start_failure_is_retried(tmp_path, monkeypatch):
    """Codex: a failed thread start must not leave a dead reference that blocks every retry."""
    now = {"t": 0.0}
    log = ql.QuoteLog(tmp_path, clock=lambda: now["t"])
    calls = {"n": 0}

    class Flaky:
        def __init__(self, *a, **k):
            pass

        def start(self):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("can't start new thread")
    monkeypatch.setattr(ql.threading, "Thread", Flaky)
    monkeypatch.setattr(ql.atexit, "register", lambda fn: None)
    log.observe(tick())
    assert log._thread is None and log.failed == 1 and log.queue.qsize() == 1   # record still kept
    log.observe(tick(recv=T0 + timedelta(seconds=1)))
    assert calls["n"] == 1                                       # backing off
    now["t"] = 6.0
    log.observe(tick(recv=T0 + timedelta(seconds=7)))
    assert log._thread is not None and calls["n"] == 2


def test_a_full_queue_never_keeps_the_writer_offline(tmp_path, monkeypatch):
    """Codex round 2: start retries do not depend on a successful enqueue."""
    log = ql.QuoteLog(tmp_path)
    log.queue = __import__("queue").Queue(maxsize=1)
    log.queue.put_nowait(("2026-11-18", {}))                   # full
    started = []

    class Ok:
        def __init__(self, *a, **k):
            pass

        def start(self):
            started.append(1)
    monkeypatch.setattr(ql.threading, "Thread", Ok)
    monkeypatch.setattr(ql.atexit, "register", lambda fn: None)
    log.observe(tick())
    assert started and log.dropped == 1


@pytest.mark.parametrize("cap,free", [(10, 10 ** 12), (10 ** 9, 1)])
def test_disk_guards_stop_writes(tmp_path, monkeypatch, cap, free):
    """Codex round 3: a per-day size cap and a free-space reserve protect trading persistence."""
    monkeypatch.setattr(ql, "DAY_BYTES_MAX", cap)
    monkeypatch.setattr(ql.shutil, "disk_usage", lambda p: type("U", (), {"free": free})())
    log = make(tmp_path)
    (tmp_path / "2026-11-18" / ql.FILE).write_text("x" * 20, encoding="utf-8")
    log.observe(tick())
    log.drain()
    assert log.capped == 1 and (tmp_path / "2026-11-18" / ql.FILE).read_text(encoding="utf-8") == "x" * 20


LINE = len(json.dumps(ql.record(tick(), None, 20.0), separators=(",", ":"))) + 1


@pytest.mark.parametrize("size,free,writes", [
    (1000 - LINE, 10 ** 12, True),         # the append lands exactly on the day cap: written
    (1000 - LINE + 1, 10 ** 12, False),    # the append would cross the cap by one byte: stopped
    (0, 2000 + LINE, True),                # free space after the append equals the reserve: written
    (0, 2000 + LINE - 1, False),           # the append would dip one byte into the reserve: stopped
])
def test_disk_guard_boundaries_include_the_pending_append(tmp_path, monkeypatch, size, free, writes):
    monkeypatch.setattr(ql, "DAY_BYTES_MAX", 1000)
    monkeypatch.setattr(ql, "FREE_BYTES_MIN", 2000)
    monkeypatch.setattr(ql.shutil, "disk_usage", lambda p: type("U", (), {"free": free})())
    log = make(tmp_path)
    target = tmp_path / "2026-11-18" / ql.FILE
    target.write_bytes(b"x" * (size - 1) + b"\n" if size else b"")   # a complete previous line
    log.observe(tick())
    log.drain()
    assert (target.stat().st_size == size + LINE) is writes and log.capped == (0 if writes else 1)


def test_the_fresh_line_byte_counts_against_the_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(ql, "DAY_BYTES_MAX", 1000)
    monkeypatch.setattr(ql.shutil, "disk_usage", lambda p: type("U", (), {"free": 10 ** 12})())
    log = make(tmp_path)
    target = tmp_path / "2026-11-18" / ql.FILE
    target.write_bytes(b"x" * (1000 - LINE))                    # cut short: no trailing newline
    log.observe(tick())
    log.drain()
    assert log.capped == 1 and target.stat().st_size == 1000 - LINE   # +1 fresh-line byte would cross


def test_exit_flush_waits_for_a_batch_in_flight_and_keeps_order(tmp_path, monkeypatch):
    """Codex final review: the daemon has dequeued batch 1 and is writing it slowly when the exit
    hook runs; the hook waits, then writes batch 2 after it."""
    import threading
    log = make(tmp_path)
    log.observe(tick(recv=T0))
    real_open = open
    started, release = threading.Event(), threading.Event()

    def slow_open(p, *a, **k):
        if str(p).endswith(ql.FILE) and not started.is_set():
            started.set()
            release.wait(5)
        return real_open(p, *a, **k)
    import builtins
    monkeypatch.setattr(builtins, "open", slow_open)
    daemon = threading.Thread(target=log.drain)
    daemon.start()
    started.wait(5)                                        # batch 1 is in flight
    log.observe(tick(recv=T0 + timedelta(seconds=1)))       # batch 2 queued
    threading.Timer(0.2, release.set).start()
    log.flush_at_exit(budget_seconds=3)
    daemon.join(5)
    recvs = [r["recv"][11:19] for r in lines(tmp_path)]
    assert recvs == ["10:30:00", "10:30:01"]


def test_a_cut_short_record_never_merges_with_the_next(tmp_path):
    log = make(tmp_path)
    target = tmp_path / "2026-11-18" / ql.FILE
    target.write_bytes(b'{"kind":"tick","bid":1')           # partial line from an interrupted write
    log.observe(tick())
    log.drain()
    rows = target.read_bytes().split(b"\n")
    assert rows[0] == b'{"kind":"tick","bid":1' and json.loads(rows[1])["instrument"] == OPT


def test_production_constants():
    assert ql.DAY_BYTES_MAX == 200 * 1024 * 1024 and ql.FREE_BYTES_MIN == 2 * 1024 ** 3


def test_observe_never_waits_for_a_stuck_writer(tmp_path, monkeypatch):
    """A writer blocked on a slow disk never delays the feed thread: observe only enqueues, and a
    full queue drops (counted) instead of waiting."""
    import threading
    import time as _time
    gate = threading.Event()
    log = ql.QuoteLog(tmp_path)
    log.queue = __import__("queue").Queue(maxsize=50)
    monkeypatch.setattr(log, "drain", lambda limit=None: gate.wait(10) or 0)   # disk "hangs"
    monkeypatch.setattr(ql.atexit, "register", lambda fn: None)
    start = _time.perf_counter()
    for i in range(5_000):
        log.observe(tick(recv=T0 + timedelta(milliseconds=i)))
    elapsed = _time.perf_counter() - start
    gate.set()
    assert elapsed < 2.0 and log.dropped >= 5_000 - 50


def test_bid_ask_are_the_raw_top_of_book_and_ltp_is_never_relabelled(tmp_path):
    """bid/ask come only from the depth quote; LTP is a separate field and appears as a source
    only under the label 'ltp' (the engine's own fallback), never as 'bid' or 'ask'."""
    feed = {"fullFeed": {"marketFF": {"ltpc": {"ltp": 174.2, "ltt": int(T0.timestamp() * 1000)},
                                      "marketLevel": {"bidAskQuote": [{"bidP": 0, "askP": 0}]}}}}
    t = tick_from_feed(OPT, feed, received_at=T0)
    r = ql.record(t, None, 20.0)
    assert r["bid"] is None and r["ask"] is None and r["ltp"] == 174.2
    assert r["exit_source"] == "ltp" and r["entry_source"] == "ltp"


def test_exit_flush_never_blocks_on_a_stalled_disk(tmp_path, monkeypatch):
    """Gate review: a hung write during the exit flush cannot hold the process past the budget."""
    import threading
    import time as _time
    log = make(tmp_path)
    log.observe(tick())
    hang = threading.Event()
    monkeypatch.setattr(log, "_drain", lambda limit: hang.wait(30) or 0)   # disk never returns
    start = _time.perf_counter()
    log.flush_at_exit(budget_seconds=0.5)
    elapsed = _time.perf_counter() - start
    hang.set()
    assert elapsed < 1.5


def test_health_line_carries_every_loss_counter(tmp_path):
    log = make(tmp_path)
    log.dropped, log.failed, log.no_folder, log.capped = 1, 2, 3, 4
    log._last_recv[OPT] = T0
    h = log.health(T0 + timedelta(seconds=90))
    assert (h["dropped"], h["failed"], h["no_folder"], h["capped"]) == (1, 2, 3, 4)
    assert h["seconds_since_update"][OPT] == 90.0 and "queued" in h


def test_queued_lines_are_flushed_at_exit(tmp_path):
    log = make(tmp_path)
    for i in range(3):
        log.observe(tick(recv=T0 + timedelta(seconds=i)))
    assert log.flush_at_exit() == 3 and len(lines(tmp_path)) == 3


def test_a_folder_error_on_one_day_does_not_lose_the_other(tmp_path, monkeypatch):
    """Codex: a stat error on one day folder is counted for that day only."""
    log = make(tmp_path)
    (tmp_path / "2026-11-19").mkdir()
    log.observe(tick())
    log.observe(tick(recv=T0 + timedelta(days=1), ltt=T0 + timedelta(days=1)))
    real = Path.is_dir
    monkeypatch.setattr(Path, "is_dir", lambda self: (_ for _ in ()).throw(PermissionError("x"))
                        if self.name == "2026-11-18" else real(self))
    log.drain()
    assert log.failed == 1 and len(lines(tmp_path, "2026-11-19")) == 1


def test_disabled_by_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("NIFTY_QUOTE_LOG", "0")
    settings = Settings(storage=StorageConfig(data_dir=str(tmp_path)))
    assert ql.QuoteLog.from_settings(settings).enabled is False


def test_off_under_pytest_unless_explicitly_enabled(tmp_path, monkeypatch):
    monkeypatch.delenv("NIFTY_QUOTE_LOG", raising=False)
    settings = Settings(storage=StorageConfig(data_dir=str(tmp_path)))
    assert ql.QuoteLog.from_settings(settings).enabled is False       # PYTEST_CURRENT_TEST is set
    monkeypatch.setenv("NIFTY_QUOTE_LOG", "1")
    assert ql.QuoteLog.from_settings(settings).enabled is True


# ------------------------------------------------------------------ no behaviour change
def test_market_state_tick_handling_is_unchanged(tmp_path, monkeypatch):
    monkeypatch.setenv("NIFTY_QUOTE_LOG", "0")
    settings = Settings(storage=StorageConfig(data_dir=str(tmp_path)))
    on, off = MarketState(settings), MarketState(settings)
    monkeypatch.setenv("NIFTY_QUOTE_LOG", "1")
    on = MarketState(settings)
    on.quote_log._ensure_thread = lambda: None
    for state in (on, off):
        state.on_tick(tick())
    assert on.latest_tick(OPT) == off.latest_tick(OPT)


def test_a_failing_quote_log_never_breaks_on_tick(tmp_path, monkeypatch):
    """Codex: even if the observer raised, the tick must still be stored for pricing/freshness."""
    settings = Settings(storage=StorageConfig(data_dir=str(tmp_path)))
    state = MarketState(settings)
    state.quote_log.observe = lambda t: (_ for _ in ()).throw(RuntimeError("boom"))
    state.on_tick(tick())
    assert state.latest_tick(OPT) == tick()


def test_observe_swallows_everything(tmp_path):
    log = make(tmp_path)
    log.record_error = None
    original = ql.record
    try:
        ql.record = lambda *a: (_ for _ in ()).throw(ValueError("x"))
        log.observe(tick())
    finally:
        ql.record = original
    assert log.failed == 1
