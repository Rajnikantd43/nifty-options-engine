"""Edge research of 23 Dec 2026: hand-calculated cases, look-ahead and registration tests.

All prices here are SYNTHETIC fixtures. They test code, never a market claim.
"""

import math
from datetime import date, timedelta

import numpy as np
import pytest

from app.config.settings import Settings
from app.positions import charges
from research.edge_dec23 import data, model, registration, signals, stats
from research.edge_dec23.simulate import Setting, first_open, next_expiry, simulate

CLEAN = Setting(iv_ratio=1.0, spread=0.0, stop=None)


def sessions(n, start=date(2014, 1, 1)):
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.strftime("%Y%m%d"))
        d += timedelta(days=1)
    return np.array(out)


def synthetic(n=330, seed=1, vix=15.0, flat=False):
    """SYNTHETIC random walk, for code tests only."""
    rng = np.random.default_rng(seed)
    step = rng.normal(0, 0.0 if flat else 0.0005, (n, data.MINUTES))
    close = 6000 * np.exp(np.cumsum(step.ravel())).reshape(n, -1)
    opens = np.c_[np.r_[6000, close[:-1, -1]], close[:, :-1]]
    bar = np.stack([opens, np.maximum(opens, close), np.minimum(opens, close), close], 2)
    bank = bar * (1 + (0 if flat else 1) * rng.normal(0, 0.002, (n, data.MINUTES, 1)))
    v = np.full((n, data.MINUTES, 4), vix)
    return {"dates": sessions(n), "NIFTY": bar, "BANKNIFTY": bank, "INDIAVIX": v, "NIFTY_F1": bar}


def entry(row, decision, exit_, direction, hold=0):
    return signals.Entries(np.array([row]), np.array([data.slot(decision)]),
                           np.array([data.slot(exit_)]), np.array([direction]), hold)


# ------------------------------------------------------------ data
def test_index_bars_are_end_stamped():
    assert data.slot("09:16") == 0 and data.slot("15:30") == 374


def test_parse_skips_pre_open_post_close_and_bad_rows():
    lines = ["NIFTY,20190220,09:08,1,1,1,1", "NIFTY,20190220,09:16,1,3,1,2", "junk",
             "NIFTY,20190220,16:38,1,1,1,1", "NIFTY,20190220,09:17,x,1,1,1"]
    assert [r[1] for r in data.parse(lines)] == [0]
    assert not data.valid_bar(10, 9, 8, 9) and data.valid_bar(10, 11, 8, 9)


def test_conflicting_duplicates_become_missing(tmp_path):
    for folder, last in (("a", "2"), ("b", "2"), ("c", "2.5")):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "NIFTY.txt").write_text(f"NIFTY,20190220,09:16,1,3,1,{last}\n"
                                                     "NIFTY,20190220,09:17,1,3,1,2\n")
    days, stat = data.load_symbol(tmp_path, "NIFTY")
    assert np.isnan(days["20190220"][0]).all() and days["20190220"][1, 3] == 2
    assert stat["duplicate_conflict"] == 1 and stat["duplicate_same"] == 3


def test_expiry_flags_monthly_then_weekly_and_holiday_shift():
    days = [d for d in sessions(60) if d != "20140227"]              # last Thursday of Feb missing
    monthly = {d for d, f in zip(days, data.expiry_flags(days)) if f}
    assert monthly == {"20140130", "20140226"}
    weekly = {d for d, f in zip(days, data.expiry_flags(days, "20140101")) if f}
    assert {"20140102", "20140109", "20140226"} <= weekly


# ------------------------------------------------------------ model
def test_black_scholes_matches_a_hand_calculated_value():
    # S=K=100, sigma=20%, T=1, no rates: 100*(2N(0.1)-1) = 7.9655674554
    assert float(model.option_price(100, 100, 0.2, 1.0, True, rate=0, carry=0)) == pytest.approx(7.96557, abs=1e-4)
    assert float(model.option_price(100, 90, 0.2, 0.0, True)) == pytest.approx(10.0)
    x = np.linspace(-5, 5, 41)
    assert np.allclose(model.ncdf(x), [0.5 * (1 + math.erf(v / math.sqrt(2))) for v in x], atol=2e-7)


def test_implied_vol_inverts_the_price_and_rejects_impossible_ones():
    p = model.option_price(25000, 25000, 0.13, 4 / 252, False)
    assert float(model.implied_vol(p, 25000, 25000, 4 / 252, False)) == pytest.approx(0.13, abs=1e-5)
    assert np.isnan(model.implied_vol(np.array(-1.0), 25000, 25000, 4 / 252, True))


def test_clocks():
    # after the last minute with one session / one day to go
    assert model.years_left(model.SESSION, 374, 1, 1) == pytest.approx(1 / 252)
    assert model.years_left(model.CALENDAR, 374, 1, 1) == pytest.approx(1 / 365)
    # before anything has traded the session clock still holds a full extra day
    assert model.years_left(model.SESSION, -1, 1, 1) == pytest.approx(2 / 252)


def test_charges_equal_the_engine():
    settings = Settings()
    ours = model.Costs()
    for premium in (3.0, 150.0, 420.5):
        assert float(ours.order(premium, 65, False)) == pytest.approx(
            charges.order_charges(premium, 65, "BUY", settings), abs=1e-6)
        assert float(ours.order(premium, 65, True)) == pytest.approx(
            charges.order_charges(premium, 65, "SELL", settings), abs=1e-6)


def test_net_rupees_by_hand():
    # mids 100 -> 110, half-spreads 0.25 and 0.275: buy 100.25, sell 109.725
    buy, sell = 100.25 * 65, 109.725 * 65
    fees = 0.0003503 + 0.000001
    cost = (20 + buy * fees) * 1.18 + buy * 0.00003 + (20 + sell * fees) * 1.18 + sell * 0.0015
    assert float(model.net_rupees(100.0, 110.0, 65)) == pytest.approx(sell - buy - cost, abs=1e-6)


# ------------------------------------------------------------ simulator
def test_fills_use_the_bar_after_the_decision():
    d = synthetic(flat=True)
    k = 20
    d["NIFTY"][k, data.slot("10:01"), 0] = 6010.0        # open right after the 10:00 decision
    d["NIFTY"][k, data.slot("15:16"), 0] = 6030.0
    out = simulate(signals.Market(d), entry(k, "10:00", "15:15", 1), CLEAN)
    assert out["points"][0] == pytest.approx((6030 - 6010) * 25000 / 6000)


def test_a_flat_market_costs_decay_and_charges():
    m = signals.Market(synthetic(flat=True))
    out = simulate(m, entry(20, "09:20", "15:15", 0), CLEAN)
    after = next_expiry(m.dates)[0][20]
    a, b = (sum(float(model.option_price(25000, 25000, 0.15, (after + (374 - s) / 375) / 252, c))
                for c in (True, False)) for s in (data.slot("09:20"), data.slot("15:15")))
    assert out["gross_mid"][0] == pytest.approx((b - a) * 65, abs=0.05)
    assert out["net"][0] < out["gross_mid"][0] - 4 * 20 * 1.18 + 0.01        # four orders


def test_loss_stop_exits_at_the_next_open():
    d = synthetic(flat=True)
    k, s = 20, data.slot("11:00")
    d["NIFTY"][k, s:, 3] = 5900.0                          # crash closes the 11:00 bar
    d["NIFTY"][k, s + 1:, 0] = 5900.0
    d["NIFTY"][k, s + 1, 0] = 5890.0
    held = simulate(signals.Market(d), entry(k, "10:00", "15:15", 1), Setting(iv_ratio=1.0, spread=0.0))
    assert held["stopped"][0]
    assert held["points"][0] == pytest.approx(-110 * 25000 / 6000)


def test_first_open_waits_at_most_five_minutes():
    o = np.full((2, 20), np.nan)
    o[0, 9], o[1, 11] = 1.0, 1.0
    assert first_open(o, np.array([5, 5])).tolist()[0] == 1.0
    assert np.isnan(first_open(o, np.array([5, 5]))[1])


def test_delay_moves_both_fills():
    d = synthetic(flat=True)
    d["NIFTY"][20, data.slot("10:06"), 0] = 6010.0
    out = simulate(signals.Market(d), entry(20, "10:00", "15:15", -1),
                   Setting(iv_ratio=1.0, spread=0.0, stop=None, delay=5))
    assert out["points"][0] == pytest.approx(10 * 25000 / 6000)


# ------------------------------------------------------------ rules
def test_noise_area_hand_case():
    d = synthetic(60, flat=True)
    d["NIFTY"][10:24, :, 3] = 6060.0                       # each of 14 sessions sits 1% above its open
    d["NIFTY"][10:24, 1:, 0] = 6060.0
    d["NIFTY"][23, -1, 3] = 6000.0                         # previous close
    d["NIFTY"][24, data.slot("10:30"):data.slot("12:00"), 3] = 6070.0    # beyond +1%
    e = signals.h1_noise_area(signals.Market(d))
    i = list(e.row).index(24)
    assert (e.direction[i], e.decision[i], e.exit[i]) == (1, data.slot("10:30"), data.slot("12:00"))


def test_late_chase_and_expiry_reversal_directions():
    d = synthetic(60, flat=True)
    m0 = signals.Market(d)
    k = int(np.flatnonzero(m0.expiry)[0])
    d["NIFTY"][k, data.slot("11:00"):, 3] = 6090.0         # +1.5%, sd = 0.945%
    m = signals.Market(d)
    e2, e3 = signals.h2_expiry_reversal(m), signals.h3_late_chase(m)
    assert e2.direction[list(e2.row).index(k)] == -1
    assert e3.direction[list(e3.row).index(k)] == 1


def test_turn_of_month_rows():
    m = signals.Market(synthetic(60))
    e = signals.h6_turn_of_month(m)
    # Jan 2014: last session Fri 31st, so enter Thu 30th and leave on the 3rd session of Feb
    assert m.dates[e.row[0]] == "20140130" and m.dates[e.row[0] + e.hold] == "20140205"


@pytest.mark.parametrize("name", list(signals.RULES))
def test_no_rule_reads_past_its_decision_bar(name):
    base = synthetic(330, seed=3)
    before = signals.RULES[name](signals.Market(base))
    assert len(before.row) > 0
    i = len(before.row) // 2
    k, s = before.row[i], before.decision[i]
    bad = {key: value.copy() for key, value in base.items()}
    for key in ("NIFTY", "BANKNIFTY"):
        bad[key][k, s + 1:] *= 1.02                       # later that day (below the 3% data filter)
        bad[key][k + 1:] *= 0.9                           # every later day
    bad["INDIAVIX"][k, s + 1:] = 40.0
    bad["INDIAVIX"][k + 1:] = 40.0
    after = signals.RULES[name](signals.Market(bad))
    j = list(after.row).index(k)
    assert after.decision[j] == s and after.direction[j] == before.direction[i]
    past = before.row < k
    assert np.array_equal(before.row[past], after.row[after.row < k])


def test_every_rule_changes_when_its_own_past_changes():
    """The look-ahead test would be empty if rules ignored their inputs."""
    base = synthetic(330, seed=3)
    other = synthetic(330, seed=4)
    for name in ("H1", "H2", "H3", "H4", "H5"):
        a, b = (signals.RULES[name](signals.Market(x)) for x in (base, other))
        assert a.row.tolist() != b.row.tolist() or a.direction.tolist() != b.direction.tolist()


# ------------------------------------------------------------ statistics
def test_holm_by_hand():
    assert stats.holm([0.01, 0.04, 0.03]).tolist() == pytest.approx([0.03, 0.06, 0.06])


def test_block_bootstrap_keeps_weeks_together():
    days = np.repeat(sessions(200)[::5], 5)               # five identical trades in each week
    values = np.repeat(np.random.default_rng(0).normal(0, 1, 40), 5)
    clustered = stats.block_bootstrap(values, days)
    assert clustered["weeks"] == 40
    assert clustered["hi"] - clustered["lo"] > 3 * values.std() / math.sqrt(200) * 1.5
    assert stats.block_bootstrap(values + 5, days)["p"] < 0.001


def test_drawdown():
    assert stats.max_drawdown([5, -3, -4, 10]) == -7


# ------------------------------------------------------------ registration
def test_the_registration_has_not_been_edited():
    registration.check()


def test_an_edited_registration_is_refused(tmp_path, monkeypatch):
    changed = tmp_path / "doc.md"
    changed.write_text("changed" + registration.DOC.read_text(encoding="utf-8"), encoding="utf-8")
    assert registration.registered_hash(changed) != registration.registered_hash()
