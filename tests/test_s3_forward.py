"""S3 forward tracker: frozen rules, parity with the research screen, live recording."""

import csv
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from app.config.settings import Settings, StorageConfig
from app.market_data.models import Candle, OptionChainSnapshot, OptionLeg, OptionStrike, OptionType
from app.storage.csv_store import CsvStore
from app.strategies import s3_gap_fill as s3
from app.utils.time_utils import IST


def bar(day, hh, mm, o, h, l, c):
    return Candle("NSE_INDEX|Nifty 50", datetime(day.year, day.month, day.day, hh, mm, tzinfo=IST),
                  5, o, h, l, c, closed=True)


DAY = date(2026, 10, 12)
PREV = date(2026, 10, 9)
EXPIRIES = ("2026-10-13", "2026-10-20")


def full_session(day, price=22_500.0):
    """All 75 regular bars, 09:15 .. 15:25, flat around `price`."""
    start = datetime(day.year, day.month, day.day, 9, 15, tzinfo=IST)
    return [Candle("NSE_INDEX|Nifty 50", start + timedelta(minutes=5 * i), 5,
                   price, price + 5, price - 5, price, closed=True) for i in range(75)]


def history(gap_open=22_560.0, stall_close=22_540.0, later=(), drop=()):
    """Two complete prior sessions (ATR warm-up, close 22,500), then 09:15-09:25 today."""
    prev = full_session(date(2026, 10, 8)) + full_session(PREV)
    today = [bar(DAY, 9, 15, gap_open, gap_open + 10, gap_open - 10, gap_open - 5),
             bar(DAY, 9, 20, gap_open - 5, gap_open, stall_close - 5, stall_close + 5),
             bar(DAY, 9, 25, stall_close + 5, stall_close + 8, stall_close - 4, stall_close)]
    today = [b for b in today if (b.start.hour, b.start.minute) not in drop]
    return prev + today + list(later)


# ------------------------------------------------------------ frozen rules

def test_up_gap_that_stalls_is_a_short_toward_the_previous_close():
    candles = history()                 # +0.27% gap, 09:25 close below the open
    today = s3.session_bars(candles, DAY)
    signal, reason = s3.decide(today, s3.previous_close(candles, DAY), 20.0)
    assert reason == "signal" and signal["direction"] == -1
    assert signal["target"] == 22_500
    assert signal["stop"] == pytest.approx(22_570 + 0.25 * 20.0)


@pytest.mark.parametrize("gap_open,stall_close,why", [
    (22_520.0, 22_510.0, "outside"),     # +0.09% gap: too small
    (22_700.0, 22_690.0, "outside"),     # +0.89% gap: too large
    (22_560.0, 22_565.0, "did not stall"),
])
def test_no_signal_cases_are_explained(gap_open, stall_close, why):
    candles = history(gap_open, stall_close)
    signal, reason = s3.decide(s3.session_bars(candles, DAY), 22_500.0, 20.0)
    assert signal is None and why in reason


def test_stop_wins_when_a_bar_touches_both_and_time_exit_at_1510():
    hit = bar(DAY, 10, 0, 22_540, 22_580, 22_490, 22_530)
    assert s3.check_exit(-1, 22_575, 22_500, hit) == ("STOP", 22_575)
    late = bar(DAY, 15, 10, 22_530, 22_535, 22_525, 22_528)
    assert s3.check_exit(-1, 22_575, 22_500, late) == ("TIME", 22_528)


# ---------------------------------------------------- live recording flow

def chain_at(moment, bid, ask, key="NSE_FO|PE22550", expiry="2026-10-13"):
    leg = OptionLeg(instrument_key=key, option_type=OptionType.PE, last_price=(bid + ask) / 2,
                    bid_price=bid, ask_price=ask)
    return OptionChainSnapshot("NSE_INDEX|Nifty 50", expiry, moment, 22_540.0,
                               (OptionStrike(22_550.0, expiry, put=leg),))


@dataclass
class Inputs:
    closed_candles: list
    option_chain: object
    spot: float
    now: datetime


AT_0930 = datetime(2026, 10, 12, 9, 30, 3, tzinfo=IST)
TARGET_BAR = bar(DAY, 9, 30, 22_540, 22_545, 22_495, 22_498)      # reaches 22,500


@pytest.fixture
def store(tmp_path):
    settings = Settings(storage=StorageConfig(data_dir=str(tmp_path / "data")))
    store = CsvStore(settings, DAY)
    store.ensure_ready()
    store.settings_for_test = settings
    return store


def run(store, candles, chain, when, tracker=None, spot=22_540.0):
    tracker = tracker or s3.S3ForwardTracker(store.settings_for_test)
    tracker.on_cycle(Inputs(candles, chain, spot, when), store, 65, when, EXPIRIES)
    return tracker


def statuses(store):
    return [r["status"] for r in store.read(s3.FILE)]


def test_a_signal_is_entered_at_the_ask_and_closed_at_the_bid_net_of_charges(store):
    tracker = run(store, history(), chain_at(AT_0930, 99.0, 100.0), AT_0930)
    at_0935 = AT_0930 + timedelta(minutes=5)
    run(store, history(later=[TARGET_BAR]), chain_at(at_0935, 130.0, 131.0), at_0935, tracker)
    rows = store.read(s3.FILE)
    assert statuses(store) == ["OPEN", "CLOSED"]
    closed = rows[-1]
    assert closed["exit_reason"] == "TARGET" and closed["exit_quality"] == "TIMELY"
    assert float(closed["entry_fill"]) == 100.0 and float(closed["exit_fill"]) == 130.0
    assert float(closed["gross"]) == pytest.approx(30.0 * 65)
    assert float(closed["net"]) < float(closed["gross"])
    assert closed["protocol_version"] == s3.EXECUTION_PROTOCOL
    # A restart later the same day must not enter again.
    run(store, history(later=[TARGET_BAR]), None, at_0935 + timedelta(minutes=5))
    assert statuses(store) == ["OPEN", "CLOSED"]


def test_entry_after_the_60_second_fill_window_is_missed(store):
    run(store, history(), chain_at(AT_0930, 99, 100), AT_0930 + timedelta(seconds=75))
    assert statuses(store) == ["MISSED"]


@pytest.mark.parametrize("drop,why", [((9, 15), "09:15"), ((9, 20), "09:20")])
def test_a_missing_opening_bar_is_no_data_not_no_signal(store, drop, why):
    run(store, history(drop=(drop,)), chain_at(AT_0930, 99, 100), AT_0930)
    row = store.read(s3.FILE)[-1]
    assert row["status"] == "NO_DATA" and why in row["reason"]


def test_a_missing_previous_close_bar_is_no_data(store):
    candles = [c for c in history() if not (c.start.date() == PREV and c.start.hour == 15
                                            and c.start.minute == 25)]
    run(store, candles, chain_at(AT_0930, 99, 100), AT_0930)
    assert store.read(s3.FILE)[-1]["reason"] == "previous session's 15:25 bar missing"


def test_a_chain_on_the_wrong_expiry_is_never_priced(store):
    run(store, history(), chain_at(AT_0930, 99, 100, expiry="2026-10-20"), AT_0930)
    row = store.read(s3.FILE)[-1]
    assert row["status"] == "OPEN_UNPRICED" and "not the nearest" in row["reason"]
    assert row["entry_fill"] == "" and row["expiry"] == "2026-10-13"


def test_corrupt_state_with_an_empty_journal_fails_closed(store):
    (store.root / "s3_state.json").write_text("{not json", encoding="utf-8")
    run(store, history(), chain_at(AT_0930, 99, 100), AT_0930)
    assert statuses(store) == ["ERROR"]
    run(store, history(), chain_at(AT_0930, 99, 100), AT_0930 + timedelta(seconds=10))
    assert statuses(store) == ["ERROR"]          # still no entry


def test_a_lost_state_file_recovers_from_the_journal_without_reentering(store):
    run(store, history(), chain_at(AT_0930, 99, 100), AT_0930)
    (store.root / "s3_state.json").unlink()
    at_0935 = AT_0930 + timedelta(minutes=5)
    run(store, history(later=[TARGET_BAR]), chain_at(at_0935, 130, 131), at_0935)
    rows = store.read(s3.FILE)
    assert statuses(store) == ["OPEN", "CLOSED"]
    assert rows[-1]["exit_quality"] == "DELAYED"   # recovered paths are never 'timely'


def test_a_late_priced_exit_is_delayed_and_kept_out_of_the_tally(store, tmp_path):
    tracker = run(store, history(), chain_at(AT_0930, 99, 100), AT_0930)
    late = AT_0930 + timedelta(minutes=12)       # exit bar closed 09:35, priced 09:42
    run(store, history(later=[TARGET_BAR]), chain_at(late, 130, 131), late, tracker)
    row = store.read(s3.FILE)[-1]
    assert row["exit_quality"] == "DELAYED" and float(row["pricing_delay_min"]) > 2
    summary = s3.forward_summary(store.settings_for_test.storage.data_path())
    assert "Timely priced trades: 0" in summary and "not pooled" in summary


def test_session_end_fallback_is_unobserved_with_unknown_delay(store):
    tracker = run(store, history(), chain_at(AT_0930, 99, 100), AT_0930)
    flat = [bar(DAY, 9, 30, 22_540, 22_545, 22_535, 22_540)]
    at_1521 = datetime(2026, 10, 12, 15, 21, tzinfo=IST)
    run(store, history(later=flat), chain_at(at_1521, 95, 96), at_1521, tracker)
    row = store.read(s3.FILE)[-1]
    assert row["exit_reason"] == "SESSION_END_NO_EXIT_BAR"
    assert row["exit_quality"] == "UNOBSERVED" and row["pricing_delay_min"] == ""


def test_entry_and_exit_are_emailed_but_no_signal_days_are_not(store):
    sent = []
    tracker = s3.S3ForwardTracker(store.settings_for_test, notify=lambda s, b: sent.append((s, b)))
    run(store, history(), chain_at(AT_0930, 99.0, 100.0), AT_0930, tracker)
    at_0935 = AT_0930 + timedelta(minutes=5)
    run(store, history(later=[TARGET_BAR]), chain_at(at_0935, 130.0, 131.0), at_0935, tracker)
    subjects = [s for s, _ in sent]
    assert subjects[0] == "[PAPER][S3 FORWARD] Entry SHORT - buy 22,550 PE (2026-10-12)"
    assert subjects[1].startswith("[PAPER][S3 FORWARD] Exit TARGET - Rs +1,8")
    assert len(subjects) == 2
    assert all("PAPER TRADE ONLY" in body for _, body in sent)

    quiet = []
    other = s3.S3ForwardTracker(store.settings_for_test, notify=lambda s, b: quiet.append(s))
    other._state = None
    store_day = CsvStore(store.settings_for_test, date(2026, 10, 13))
    store_day.ensure_ready()
    at = datetime(2026, 10, 13, 9, 30, 3, tzinfo=IST)
    small_gap = [c for c in history(22_520.0, 22_510.0)]
    other.on_cycle(Inputs([*small_gap], None, 0, at), store_day, 65, at, EXPIRIES)
    assert quiet == []          # NO_DATA / NO_SIGNAL days only appear in the daily summary


def test_s3_ltp_changes_only_the_previous_close_reference(store):
    """Official close 22,620 (auction) vs last continuous trade 22,500 (15:10 bar)."""
    candles = []
    for c in history():                          # today: open 22,560, 09:25 close 22,540
        if c.start.date() == PREV and (c.start.hour, c.start.minute) == (15, 25):
            c = Candle(c.instrument_key, c.start, 5, 22_500, 22_620, 22_500, 22_620, closed=True)
        candles.append(c)
    sent = []
    official = s3.S3ForwardTracker(store.settings_for_test, notify=lambda s, b: sent.append(s))
    last_trade = s3.S3ForwardTracker(store.settings_for_test, notify=lambda s, b: sent.append(s),
                                     variant="S3-LTP")
    for tracker in (official, last_trade):
        run(store, candles, chain_at(AT_0930, 99.0, 100.0), AT_0930, tracker)

    s3_row = store.read(s3.FILE)[-1]
    ltp_row = store.read("s3ltp_forward.csv")[-1]
    # Against 22,620 the open is a DOWN gap that did not stall; against 22,500 it is
    # an UP gap that stalled: only the reference differs, and so does the decision.
    assert s3_row["status"] == "NO_SIGNAL"
    assert ltp_row["status"] == "OPEN" and ltp_row["direction"] == "SHORT"
    for row in (s3_row, ltp_row):
        assert float(row["ref_official_close"]) == 22_620
        assert float(row["ref_last_trade_close"]) == 22_500
    assert ltp_row["rules_version"].startswith("S3LTP") and s3_row["rules_version"].startswith("S3-")
    assert sent == []                             # S3 had no trade; S3-LTP is silent
    summary = s3.forward_summary(store.settings_for_test.storage.data_path())
    assert "S3 FORWARD TEST" in summary and "S3-LTP PAIRED FORWARD TEST" in summary


# ------------------------------------------- audit 2026-10-10 hardening tests

def test_unverified_opening_bars_record_no_data(store):
    tracker = s3.S3ForwardTracker(store.settings_for_test)
    tracker.on_cycle(Inputs(history(), chain_at(AT_0930, 99, 100), 22_540, AT_0930), store, 65,
                     AT_0930, EXPIRIES, reference_verified=False)
    row = store.read(s3.FILE)[-1]
    assert row["status"] == "NO_DATA" and "not verified" in row["reason"]


def test_a_chain_read_before_0930_is_never_used_to_price_the_entry(store):
    early = chain_at(AT_0930 - timedelta(seconds=20), 99, 100)
    run(store, history(), early, AT_0930)
    row = store.read(s3.FILE)[-1]
    assert row["status"] == "OPEN_UNPRICED" and "before the 09:30 decision" in row["reason"]


def test_a_state_save_failure_keeps_tracking(store, monkeypatch):
    monkeypatch.setattr(s3, "SAVE_RETRY_SECONDS", (0.0,))
    tracker = s3.S3ForwardTracker(store.settings_for_test)
    monkeypatch.setattr(s3.os, "replace", lambda *a: (_ for _ in ()).throw(OSError("locked")))
    run(store, history(), chain_at(AT_0930, 99.0, 100.0), AT_0930, tracker)
    at_0935 = AT_0930 + timedelta(minutes=5)
    run(store, history(later=[TARGET_BAR]), chain_at(at_0935, 130.0, 131.0), at_0935, tracker)
    assert statuses(store) == ["OPEN", "CLOSED"]      # cache unwritable, journal complete


def test_a_failed_final_write_is_retried_next_cycle(store, monkeypatch):
    tracker = s3.S3ForwardTracker(store.settings_for_test)
    real = store.append_one
    calls = {"n": 0}

    def flaky(name, row):
        calls["n"] += 1
        return False if calls["n"] == 1 else real(name, row)
    monkeypatch.setattr(store, "append_one", flaky)
    small_gap = history(22_520.0, 22_510.0)          # NO_SIGNAL day
    run(store, small_gap, None, AT_0930, tracker)
    assert statuses(store) == []                      # first write failed
    run(store, small_gap, None, AT_0930 + timedelta(minutes=5), tracker)
    assert statuses(store) == ["NO_SIGNAL"]           # retried, not lost


def test_state_that_is_not_an_object_fails_closed(store):
    (store.root / "s3_state.json").write_text("[1, 2]", encoding="utf-8")
    run(store, history(), chain_at(AT_0930, 99, 100), AT_0930)
    assert statuses(store) == ["ERROR"]


def test_shutdown_with_an_open_position_records_it_unobserved(store):
    tracker = run(store, history(), chain_at(AT_0930, 99, 100), AT_0930)
    tracker.on_shutdown(store, AT_0930 + timedelta(hours=2))
    row = store.read(s3.FILE)[-1]
    assert row["status"] == "UNPRICED" and row["exit_reason"] == "SESSION_STOPPED_BEFORE_EXIT"
    assert row["exit_quality"] == "UNOBSERVED" and row["exit_fill"] == ""


def test_runner_replaces_opening_bars_from_rest_and_flags_partial_ones(monkeypatch):
    from types import SimpleNamespace
    from app.broker.upstox import BrokerError
    from app.engine.runner import Runner
    partial = bar(DAY, 9, 15, 22_600, 22_610, 22_590, 22_605)        # rebuilt from late ticks
    rest_rows = [[datetime(2026, 10, 12, 9, m, tzinfo=IST).isoformat(), 22_560, 22_570, 22_550,
                  22_555, 0, 0] for m in (15, 20, 25)]
    runner = SimpleNamespace(settings=Settings(), live_since=datetime(2026, 10, 12, 9, 17, tzinfo=IST),
                             client=SimpleNamespace(intraday_candles=lambda *a: rest_rows),
                             S3_OPENING_BARS=Runner.S3_OPENING_BARS,
                             _in_s3_decision_window=Runner._in_s3_decision_window)
    inputs = Inputs([partial], None, 22_555, AT_0930)
    fixed, verified = Runner._s3_reference(runner, inputs, AT_0930)
    assert verified and [c.open for c in fixed.closed_candles] == [22_560, 22_560, 22_560]

    def down(*a):
        raise BrokerError("offline")
    runner.client = SimpleNamespace(intraday_candles=down)
    _, verified = Runner._s3_reference(runner, inputs, AT_0930)
    assert verified is False            # 09:15 bar began before the feed was live

    runner.live_since = datetime(2026, 10, 12, 9, 5, tzinfo=IST)
    _, verified = Runner._s3_reference(runner, inputs, AT_0930)
    assert verified is True             # feed live for every opening bar


def test_disabled_tracker_records_nothing(tmp_path):
    settings = Settings(storage=StorageConfig(data_dir=str(tmp_path / "data")),
                        s3_forward_enabled=False)
    store = CsvStore(settings, DAY)
    s3.S3ForwardTracker(settings).on_cycle(Inputs(history(), None, 0, AT_0930), store, 65,
                                           AT_0930, EXPIRIES)
    assert not store.path(s3.FILE).exists()


# --------------------------------------- parity with the research definition

HISTORY = Path(r"C:\NiftyData\history")


@pytest.mark.skipif(not (HISTORY / "screens" / "S3.csv").exists(), reason="research history absent")
def test_live_rules_reproduce_every_research_s3_trade():
    """The forward tracker must be the SAME strategy that was tested, not a cousin."""
    from research.download_history import load_index
    nifty = load_index("NIFTY")
    days = sorted(d for d, bars in nifty.items() if len(bars) >= 70)
    with open(HISTORY / "screens" / "S3.csv", encoding="utf-8") as handle:
        # The first 10 sessions only warm the ATR here, so compare from day 11.
        expected = {row["day"]: row for row in csv.DictReader(handle) if row["day"] >= days[10]}
    produced = {}
    for i, day in enumerate(days):
        if i < 10 or day > "2024-12-31":
            continue
        window = [bar(date.fromisoformat(d), int(t[11:13]), int(t[14:16]), o, h, l, c)
                  for d in days[i - 10:i + 1] for (t, o, h, l, c) in nifty[d]]
        the_day = date.fromisoformat(day)
        today = s3.session_bars(window, the_day)
        decision = next((b for b in today if b.start.hour == 9 and b.start.minute == 25), None)
        if decision is None:
            continue
        signal, _ = s3.decide(today, s3.previous_close(window, the_day),
                              s3.wilder_atr(window, decision.start))
        if signal is None:
            continue
        outcome = None
        for later in (b for b in today if b.start > decision.start):
            outcome = s3.check_exit(signal["direction"], signal["stop"], signal["target"], later)
            if outcome:
                break
        produced[day] = (signal, outcome)
    assert set(produced) == set(expected)
    for day, (signal, outcome) in produced.items():
        row = expected[day]
        assert ("LONG" if signal["direction"] > 0 else "SHORT") == row["direction"]
        assert signal["stop"] == pytest.approx(float(row["stop"]), abs=0.05)
        assert outcome[0] == row["how"]
