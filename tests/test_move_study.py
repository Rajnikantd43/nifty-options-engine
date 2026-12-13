"""30 Oct 2026 (review R5): study M1 never prices an exit it did not observe. Synthetic
option paths; no history read."""
import pytest

from research import move_study as m1

DAY, EXPIRY, CLOCK = "2026-01-12", "2026-01-13", "10:00"


@pytest.fixture
def path(monkeypatch):
    """Entry print 100 at 10:00; `quotes` maps minutes after entry -> option close."""
    quotes = {0: 100.0}
    monkeypatch.setattr(m1, "price_at", lambda *a: 100.0)
    monkeypatch.setattr(m1, "lot_size", lambda expiry: 75)
    monkeypatch.setattr(m1, "charges", lambda *a: 0)
    monkeypatch.setattr(m1, "half", lambda price: 0.0)
    monkeypatch.setattr(m1, "contract", lambda *a: {
        f"{DAY}T{m1.clock_add(CLOCK, step)}": (price, 0.0) for step, price in quotes.items()})
    return quotes


def trade():
    return m1.fixed_trade(EXPIRY, "CE", 22800, DAY, CLOCK, None)


def test_no_post_entry_quote_is_unpriced_not_an_exit_at_the_entry_price(path):
    # The review probe: an empty path used to return net -37.5 (entry price minus spread).
    assert trade() == {"unpriced": "NO_POST_ENTRY_QUOTE", "p0": 100.0}


def test_a_gap_longer_than_ten_minutes_is_unpriced(path):
    path.update({step: 101.0 for step in range(5, 125, 5) if step not in (40, 45, 50)})
    assert trade()["unpriced"] == "PATH_GAP"                     # 35 -> 55: a hidden stop/target is possible


def test_an_aged_entry_print_counts_towards_the_first_gap(path):
    # Codex release review: a 09:50 entry print and the next quote at 10:15 is a 25-minute gap.
    del path[0]
    path[-10] = 100.0
    path.update({step: 101.0 for step in range(15, 125, 5)})
    assert trade()["unpriced"] == "NO_POST_ENTRY_QUOTE"          # at 10:05 the newest quote is 15 min old
    path[5] = 101.0                                              # at 10:00 it is 10 min old, at 10:05 fresh
    assert "unpriced" not in trade()


def test_entry_print_time_must_be_known(path):
    del path[0]
    assert trade() == {"unpriced": "ENTRY_QUOTE_TIME_UNKNOWN", "p0": 100.0}


def test_a_stale_final_quote_is_never_the_time_exit(path):
    path.update({step: 101.0 for step in range(5, 105, 5)})      # quotes stop 20 minutes before the horizon
    assert trade()["unpriced"] == "PATH_GAP"


def test_short_gaps_are_allowed_and_the_observed_target_is_the_exit(path):
    path.update({step: 101.0 for step in range(5, 125, 5) if step != 30})   # one 5-minute miss
    path[60] = 145.0
    result = trade()
    assert "unpriced" not in result and result["big"] and result["net"] == pytest.approx(45.0 * 75)


def test_time_exit_uses_the_last_fresh_quote(path):
    path.update({step: 101.0 for step in range(5, 125, 5)})
    path[120] = 90.0
    result = trade()
    assert not result["big"] and result["net"] == pytest.approx(-10.0 * 75)
    assert result["R"] == pytest.approx(-750 / (0.25 * 100 * 75))
