"""Entry-timing research gate (9 Nov 2026, research/backtest.py TimingGate). Synthetic bars only."""
from types import SimpleNamespace

from app.market_data.models import Candidate, RiskDecision
from research.backtest import TimingGate, _research_value


def bars(closes, spread=5.0):
    """Bars with a fixed range around each close (ATR = 2 * spread when flat)."""
    return [SimpleNamespace(open=c, high=c + spread, low=c - spread, close=c) for c in closes]


def gate(variant, closes, today_start=0):
    history = bars(closes)
    return TimingGate(variant, history, lambda *a: RiskDecision(approved=True, lots=1, quantity=65),
                      today_start), history


CALL, PUT = Candidate.CALL_CANDIDATE, Candidate.PUT_CANDIDATE


def ask(g, i, candidate, stop):
    g.index = i
    return g(None, candidate, None, SimpleNamespace(stop=stop), ())


def test_t2_refuses_an_extended_entry_and_keeps_a_fresh_one():
    flat = [100.0] * 14
    g, _ = gate("t2", flat + [100, 104, 108, 112, 116, 120, 130])   # +30 in 30 min, ATR about 10
    assert not ask(g, 20, CALL, 90).approved
    assert ask(g, 20, PUT, 140).approved                             # against the move: not extended
    g2, _ = gate("t2", flat + [100] * 7)
    assert ask(g2, 20, CALL, 90).approved


def test_t1_defers_then_enters_on_a_pullback_and_skips_without_one():
    closes = [100.0] * 20 + [120, 121, 113]                           # signal at 20, then pulls back
    g, _ = gate("t1", closes)                                         # ATR at 20 about 11 -> 0.5 ATR about 5.5
    first = ask(g, 20, CALL, 100)
    assert not first.approved and "T1_DEFERRED" in first.reasons
    assert not ask(g, 21, CALL, 100).approved                         # low 116: retrace 4, still waiting
    assert ask(g, 22, CALL, 100).approved                             # low 108: retrace 12 >= 0.5 ATR
    g2, _ = gate("t1", [100.0] * 20 + [120, 122, 125, 128, 131])     # never pulls back
    assert not ask(g2, 20, CALL, 100).approved
    for i in (21, 22, 23):
        assert not ask(g2, i, CALL, 100).approved
    assert not ask(g2, 24, CALL, 100).approved                        # window over: a new deferral


def test_t1_never_enters_after_the_stop_was_breached_while_waiting():
    g, _ = gate("t1", [100.0] * 20 + [120, 95])                       # dives through the stop at 100
    ask(g, 20, CALL, 100)
    result = ask(g, 21, CALL, 100)
    assert not result.approved and "T1_STOP_BREACHED_WHILE_WAITING" in result.reasons


def test_t3_waits_for_acceptance_beyond_the_broken_level():
    closes = [100.0] * 20 + [112, 113]                                 # breaks the high (105), holds
    g, _ = gate("t3", closes)
    first = ask(g, 20, CALL, 95)
    assert not first.approved and "T3_BREAKOUT_BAR_WAIT_ACCEPTANCE" in first.reasons
    assert ask(g, 21, CALL, 95).approved                               # closed 113 > 105
    g2, _ = gate("t3", [100.0] * 20 + [112, 103])                     # back inside: not accepted
    ask(g2, 20, CALL, 95)
    result = ask(g2, 21, CALL, 95)
    assert not result.approved and "T3_NOT_ACCEPTED" in result.reasons


def test_t3_leaves_non_breakout_entries_alone():
    g, _ = gate("t3", [100.0] * 20 + [99])                             # high 104 < day high 105
    assert ask(g, 20, CALL, 95).approved


def test_a_refusal_from_the_risk_engine_is_never_overturned():
    g = TimingGate("t2", bars([100.0] * 21), lambda *a: RiskDecision(approved=False, reasons=("cap",)), 0)
    g.index = 20
    assert not g(None, CALL, None, SimpleNamespace(stop=90), ()).approved


def test_only_registered_variants_are_accepted():
    assert _research_value("entry_timing", "t1") == "t1"
    import pytest
    with pytest.raises(SystemExit):
        _research_value("entry_timing", "t4")


def test_t2_never_counts_the_overnight_gap_as_the_30_minute_move():
    """Codex 9 Nov: early bars must not compare against yesterday's closes."""
    yesterday, today = [100.0] * 14, [140.0] * 5                       # gap up 40, flat opening
    g, _ = gate("t2", yesterday + today, today_start=14)
    assert ask(g, 18, CALL, 130).approved                               # bar 18: no same-session bar 30 min back
    g2, _ = gate("t2", yesterday + [140.0] * 6 + [180.0], today_start=14)
    assert not ask(g2, 20, CALL, 170).approved                          # a real same-session move still counts
