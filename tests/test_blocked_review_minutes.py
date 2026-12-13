"""rc-.47 (23 Nov): the blocked-signal what-if checks stops on 1-minute NIFTY bars and
prices exits from recorded option ticks, and reports a one-position-at-a-time total.
On 23 Nov the 09:30 PUT showed +3,199 from 5-minute chain samples but was stopped
within 30 seconds."""
import json
from datetime import timedelta

import pytest

from app.positions import charges
from app.reports import blocked_review
from tests.conftest import ist
from tests.test_charges import KEY, blocked_signal, quote, row, store  # noqa: F401 (fixture)


def minute(hour, minute_, high, low):
    return row("candles_1m.csv", timestamp=ist(hour, minute_).isoformat(),
               instrument_key="NSE_INDEX|Nifty 50", interval_minutes=1,
               open=low, high=high, low=low, close=low, closed="true")


def ticks(store, *rows):
    path = store.path("quote_observations.jsonl")
    with open(path, "a", encoding="utf-8") as handle:
        for stamp, bid, ask in rows:
            handle.write(json.dumps({"kind": "tick", "instrument": KEY, "recv": stamp.isoformat(),
                                     "bid": bid, "ask": ask}) + "\n")
        handle.write("not json\n")


def chain_says_target(store):
    # 5-minute samples only ever see the target side: the old rule called this a TARGET.
    store.append("signals.csv", [blocked_signal(0)])
    store.append("option_chain.csv", [
        quote(10, 0, 24_900, 119, 120), quote(10, 5, 24_985, 160, 161),
        quote(10, 30, 24_985, 160, 161)])


def test_chain_samples_alone_keep_the_old_result(store, settings):
    chain_says_target(store)
    [outcome] = blocked_review.evaluate(settings, store, lot_size=65)
    assert outcome.outcome == "TARGET" and outcome.exit_premium == 160


def test_a_stop_touched_between_samples_is_now_a_stop(store, settings):
    chain_says_target(store)
    store.append("candles_1m.csv", [minute(10, 0, 24_905, 24_895), minute(10, 1, 24_900, 24_855),
                                    minute(10, 2, 24_990, 24_900)])
    ticks(store, (ist(10, 0, 1), 119.0, 120.0), (ist(10, 1, 10), 100.0, 101.0),
          (ist(10, 1, 40), 96.0, 97.0), (ist(10, 2, 5), 150.0, 151.0))
    [outcome] = blocked_review.evaluate(settings, store, lot_size=65)
    assert outcome.outcome == "STOP"
    assert outcome.entry_premium == 120.0 and outcome.exit_premium == 96.0   # worst bid of the stop minute
    assert outcome.exit_at == ist(10, 2)
    assert outcome.net_per_lot == pytest.approx(
        (96 - 120) * 65 - charges.round_trip_charges(120, 96, 65, settings))


def flat(hour, minute_, until=(15, 10)):
    """Quiet 1-minute bars (no stop/target touch) from hour:minute_ up to the cutoff."""
    out, h, m = [], hour, minute_
    while (h, m) < until:
        out.append(minute(h, m, 24_905, 24_895))
        h, m = (h + 1, 0) if m == 59 else (h, m + 1)
    return out


def test_a_minute_touching_both_counts_as_the_stop(store, settings):
    chain_says_target(store)
    store.append("candles_1m.csv", [minute(10, 0, 24_905, 24_895), minute(10, 1, 24_990, 24_850)])
    [outcome] = blocked_review.evaluate(settings, store, lot_size=65)
    # nothing recorded in the stop minute: unpriced, never the later rebound bid (160 at 10:05)
    assert outcome.outcome == "UNPRICED" and outcome.net_per_lot is None and outcome.entry_premium == 120


def test_a_target_minute_uses_its_last_tick_bid(store, settings):
    chain_says_target(store)
    store.append("candles_1m.csv", [minute(10, 0, 24_910, 24_890), minute(10, 1, 24_910, 24_890),
                                    minute(10, 2, 24_910, 24_890), minute(10, 3, 24_985, 24_940)])
    ticks(store, (ist(10, 0, 3), 118.0, 121.0), (ist(10, 3, 20), 158.0, 159.0), (ist(10, 3, 50), 157.0, 158.0))
    [outcome] = blocked_review.evaluate(settings, store, lot_size=65)
    # the chain ask at 10:00:00 came before the first tick: it is the entry
    assert outcome.outcome == "TARGET" and outcome.entry_premium == 120.0 and outcome.exit_premium == 157.0
    assert outcome.exit_at == ist(10, 4)


def test_a_target_touch_in_a_partial_entry_minute_alone_is_not_trusted(store, settings):
    store.append("signals.csv", [blocked_signal(0)])
    store.append("option_chain.csv", [quote(10, 5, 24_900, 119, 120)])
    store.append("candles_1m.csv", [minute(10, 0, 24_990, 24_895), *flat(10, 1)])
    ticks(store, (ist(10, 0, 20), 119.0, 121.0), (ist(15, 9, 30), 130.0, 131.0))
    [outcome] = blocked_review.evaluate(settings, store, lot_size=65)
    assert outcome.entry_premium == 121.0 and outcome.outcome == "TIME"
    # valued at the latest recorded bid, but held until the 15:10 cutoff
    assert outcome.exit_premium == 130.0 and outcome.exit_at == ist(15, 10)


def test_a_target_touch_at_a_boundary_entry_minute_counts(store, settings):
    chain_says_target(store)                                  # chain entry exactly at 10:00:00
    store.append("candles_1m.csv", [minute(10, 0, 24_990, 24_895), *flat(10, 1)])
    ticks(store, (ist(10, 0, 40), 150.0, 151.0))
    [outcome] = blocked_review.evaluate(settings, store, lot_size=65)
    assert outcome.outcome == "TARGET" and outcome.exit_premium == 150.0


def test_sequential_respects_a_time_exit_held_to_the_cutoff(store, settings):
    store.append("signals.csv", [blocked_signal(0), blocked_signal(30)])
    store.append("option_chain.csv", [quote(10, 0, 24_900, 119, 120), quote(10, 30, 24_900, 119, 120),
                                      quote(10, 40, 24_900, 125, 126), quote(15, 5, 24_900, 125, 126)])
    store.append("candles_1m.csv", flat(10, 0))
    outcomes = blocked_review.evaluate(settings, store, lot_size=65)
    assert [o.outcome for o in outcomes] == ["TIME", "TIME"]
    assert outcomes[0].exit_at == ist(15, 10)
    assert blocked_review.sequential(outcomes)[:2] == (1, outcomes[0].net_per_lot)   # 10:30 overlaps


def test_a_gap_in_the_minute_bars_leaves_the_outcome_unpriced(store, settings):
    chain_says_target(store)
    bars = [bar for bar in flat(10, 0) if bar[0] != ist(10, 30).isoformat()]
    store.append("candles_1m.csv", bars)
    [outcome] = blocked_review.evaluate(settings, store, lot_size=65)
    assert outcome.outcome == "UNPRICED" and outcome.net_per_lot is None
    assert outcome.entry_premium == 120              # entry known: the sequential total sees it


def test_bars_ending_before_the_cutoff_leave_the_outcome_unpriced(store, settings):
    chain_says_target(store)
    store.append("candles_1m.csv", flat(10, 0, until=(15, 9)))       # 15:09 bar missing
    [outcome] = blocked_review.evaluate(settings, store, lot_size=65)
    assert outcome.outcome == "UNPRICED"


def test_a_chain_triggered_exit_uses_the_sample_bid_at_its_time(store, settings):
    chain_says_target(store)                          # no minute bars: chain samples decide
    ticks(store, (ist(10, 5, 4), 158.5, 159.5))
    [outcome] = blocked_review.evaluate(settings, store, lot_size=65)
    assert outcome.outcome == "TARGET" and outcome.exit_premium == 160
    assert outcome.exit_at == ist(10, 5)


def test_a_tick_entry_without_a_prompt_chain_quote_is_priced(store, settings):
    store.append("signals.csv", [blocked_signal(0)])
    store.append("option_chain.csv", [quote(10, 10, 24_855, 95, 96)])
    store.append("candles_1m.csv", [minute(10, 0, 24_905, 24_895), minute(10, 1, 24_900, 24_855)])
    ticks(store, (ist(10, 0, 5), 119.0, 120.0), (ist(10, 1, 30), 97.0, 98.0))
    [outcome] = blocked_review.evaluate(settings, store, lot_size=65)
    assert outcome.entry_premium == 120.0 and outcome.outcome == "STOP" and outcome.exit_premium == 97.0


def test_a_missing_entry_minute_leaves_the_outcome_unpriced(store, settings):
    """Codex rc-.47 round 7: later bars exist (here a stop at 10:20), so the chain target cannot win."""
    chain_says_target(store)
    store.append("candles_1m.csv", [minute(10, 20, 24_990, 24_850)])
    [outcome] = blocked_review.evaluate(settings, store, lot_size=65)
    assert outcome.outcome == "UNPRICED" and outcome.entry_premium == 120


def make(at, exit_after, net, reason="reward/risk 1.2 below the minimum 1.50"):
    return blocked_review.BlockedOutcome(
        decided_at=at, direction="PUT", instrument_key=KEY, strike="1", stage="RISK", reason=reason,
        entry_premium=100.0, exit_at=None if net is None else at + timedelta(minutes=exit_after),
        outcome="TARGET" if net is not None else "UNPRICED", net_per_lot=net)


def test_sequential_takes_one_position_at_a_time():
    items = [make(ist(9, 35), 20, 100.0), make(ist(9, 40), 5, 900.0),      # overlaps the first
             make(ist(9, 55), 10, -50.0), make(ist(10, 10), 5, 30.0, reason="before the entry window"),
             make(ist(10, 15), 5, 10.0)]
    assert blocked_review.sequential(items) == (3, 60.0, 0)
    text = blocked_review.render(items)
    assert "Sequential (one position at a time" in text and "3 trade(s), net +60" in text
    assert "INCOMPLETE" not in text


def test_an_unvalued_trade_stops_the_sequential_total():
    items = [make(ist(9, 35), 5, 100.0), make(ist(9, 45), 0, None), make(ist(10, 30), 5, 900.0)]
    assert blocked_review.sequential(items) == (2, 100.0, 1)
    assert "INCOMPLETE: trade 2 could not be valued" in blocked_review.render(items)


def test_a_damaged_tick_is_skipped_not_fatal(store, settings):
    chain_says_target(store)
    store.append("candles_1m.csv", [minute(10, 0, 24_905, 24_895), minute(10, 1, 24_900, 24_855)])
    path = store.path("quote_observations.jsonl")
    records = [{"kind": "tick", "instrument": KEY, "recv": ist(10, 1, 5).isoformat(), "bid": 99.0, "ask": 100.0},
               {"kind": "tick", "instrument": KEY, "recv": 12345, "bid": 1.0},
               {"kind": "tick", "instrument": KEY, "recv": {"x": 1}, "bid": 1.0},
               {"kind": "tick", "instrument": KEY, "recv": ist(10, 1, 30).isoformat(), "bid": 97.0, "ask": 98.0}]
    with open(path, "a", encoding="utf-8") as handle:
        handle.writelines(json.dumps(record) + chr(10) for record in records)
    [outcome] = blocked_review.evaluate(settings, store, lot_size=65)
    assert outcome.outcome == "STOP" and outcome.exit_premium == 97.0


def test_candidates_outside_the_entry_window_stay_out_of_the_sequential_total(store, settings):
    early = blocked_signal(20, hour=9, risk_decision="", candidate="CALL_CANDIDATE",
                           ai_decision="NO_TRADE")              # an AI veto at 09:20, not a window block
    store.append("signals.csv", [early, blocked_signal(0)])
    store.append("option_chain.csv", [quote(9, 20, 24_900, 119, 120), quote(10, 0, 24_900, 119, 120),
                                      quote(10, 5, 24_985, 160, 161)])
    outcomes = blocked_review.evaluate(settings, store, lot_size=65)
    assert [o.in_window for o in outcomes] == [False, True]
    taken, total, _ = blocked_review.sequential(outcomes)
    assert taken == 1 and total == outcomes[1].net_per_lot


def test_a_chain_stop_is_not_priced_from_a_later_rebound_tick(store, settings):
    store.append("signals.csv", [blocked_signal(0)])
    store.append("option_chain.csv", [quote(10, 0, 24_900, 119, 120), quote(10, 5, 24_855, 80, 81)])
    ticks(store, (ist(12, 0), 120.0, 121.0))            # a rebound two hours later
    [outcome] = blocked_review.evaluate(settings, store, lot_size=65)
    assert outcome.outcome == "STOP" and outcome.exit_premium == 80 and outcome.exit_at == ist(10, 5)


def test_a_fill_after_the_new_entry_cutoff_is_out_of_the_window(store, settings):
    store.append("signals.csv", [blocked_signal(44, hour=14)])
    store.append("option_chain.csv", [quote(14, 46, 24_900, 119, 120), quote(14, 50, 24_985, 160, 161)])
    [outcome] = blocked_review.evaluate(settings, store, lot_size=65)
    assert outcome.entry_premium == 120 and not outcome.in_window
    assert blocked_review.sequential([outcome])[0] == 0


def test_an_unreadable_tick_file_falls_back_to_the_chain(store, settings):
    chain_says_target(store)
    store.path("quote_observations.jsonl").mkdir()     # opening it raises an OSError
    [outcome] = blocked_review.evaluate(settings, store, lot_size=65)
    assert outcome.outcome == "TARGET" and outcome.exit_premium == 160


def test_the_sequential_line_shows_even_when_nothing_is_priced():
    items = [make(ist(9, 45), 0, None)]
    text = blocked_review.render(items)
    assert "Sequential (one position at a time" in text and "INCOMPLETE: trade 1" in text


def test_a_chain_stop_keeps_its_own_bid_over_a_rebound_tick_seconds_later(store, settings):
    store.append("signals.csv", [blocked_signal(0)])
    store.append("option_chain.csv", [quote(10, 0, 24_900, 119, 120), quote(10, 5, 24_855, 80, 81)])
    ticks(store, (ist(10, 5, 20), 120.0, 121.0))
    [outcome] = blocked_review.evaluate(settings, store, lot_size=65)
    assert outcome.outcome == "STOP" and outcome.exit_premium == 80


def test_a_time_exit_needs_a_recent_bid(store, settings):
    store.append("signals.csv", [blocked_signal(0)])
    store.append("option_chain.csv", [quote(10, 0, 24_900, 119, 120), quote(11, 0, 24_910, 150, 151)])
    store.append("candles_1m.csv", flat(10, 0))
    [outcome] = blocked_review.evaluate(settings, store, lot_size=65)
    assert outcome.outcome == "UNPRICED" and outcome.entry_premium == 120   # last bid 11:00, cutoff 15:10


def test_the_first_chain_row_with_an_ask_is_the_entry(store, settings):
    store.append("signals.csv", [blocked_signal(0)])
    store.append("option_chain.csv", [row("option_chain.csv", timestamp=ist(10, 0).isoformat(),
                                          expiry="2026-10-01", spot=24_900, strike=24_900,
                                          ce_instrument_key=KEY, ce_bid=119),
                                      quote(10, 2, 24_900, 119, 121), quote(10, 5, 24_985, 160, 161)])
    [outcome] = blocked_review.evaluate(settings, store, lot_size=65)
    assert outcome.entry_premium == 121 and outcome.outcome == "TARGET"


def test_held_extremes_start_at_the_fill(store, settings):
    store.append("signals.csv", [blocked_signal(0)])
    store.append("option_chain.csv", [quote(10, 0, 24_900, 119, 300), quote(10, 5, 24_985, 160, 161)])
    [outcome] = blocked_review.evaluate(settings, store, lot_size=65)
    assert outcome.best_premium == 160


def test_a_holding_window_entirely_inside_a_minute_bar_gap_is_unpriced(store, settings):
    chain_says_target(store)
    store.append("candles_1m.csv", [minute(9, 30, 24_905, 24_895)])     # session has bars, none after 10:00
    [outcome] = blocked_review.evaluate(settings, store, lot_size=65)
    assert outcome.outcome == "UNPRICED"


def test_a_tick_in_the_decision_second_is_not_the_entry(store, settings):
    store.append("signals.csv", [blocked_signal(0)])
    store.append("option_chain.csv", [quote(10, 2, 24_900, 119, 125), quote(10, 5, 24_985, 160, 161)])
    ticks(store, (ist(10, 0, 0) + timedelta(milliseconds=100), 100.0, 101.0))
    [outcome] = blocked_review.evaluate(settings, store, lot_size=65)
    assert outcome.entry_premium == 125
