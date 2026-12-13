import numpy as np

from research import time_machine as tm


def _path(*bars):
    a = np.array(bars, dtype=float)
    return [a[None, :, k] for k in range(4)]


def test_stop_checked_before_target_in_the_same_bar():
    outcome, exit_price = tm.walk(*_path((100, 111, 89, 100)), 100, 1, 90, 110)
    assert outcome[0] == tm.STOP and exit_price[0] == 90


def test_gap_through_stop_fills_at_the_open_not_the_stop():
    outcome, exit_price = tm.walk(*_path((100, 101, 99, 100), (85, 86, 80, 84)), 100, 1, 90, 110)
    assert outcome[0] == tm.STOP and exit_price[0] == 85


def test_short_plan_and_neither():
    outcome, exit_price = tm.walk(*_path((100, 104, 92, 95)), 100, -1, 105, 90)
    assert outcome[0] == tm.NEITHER and exit_price[0] == 95
    outcome, exit_price = tm.walk(*_path((100, 101, 89, 90)), 100, -1, 105, 90)
    assert outcome[0] == tm.TARGET and exit_price[0] == 90


def _sessions(n, drift=0.0):
    rng = np.random.default_rng(1)
    out, price = {}, 20000.0
    for i in range(n):
        bars = []
        for _ in tm.SLOTS:
            o = price
            c = o * (1 + drift + rng.normal(0, 0.001))
            bars.append((o, max(o, c) * 1.0005, min(o, c) * 0.9995, c))
            price = c
        out[f"2026-01-{i + 1:02d}" if i < 28 else f"2026-02-{i - 27:02d}"] = np.array(bars)
    return out


def test_pool_holds_only_earlier_days_and_needs_twenty():
    machine = tm.TimeMachine(_sessions(30))
    days = machine.days
    assert all(d < days[25] for d in machine.pool(days[25], 60))
    plan = tm.Plan(days[10], 5, 1, 20000, 19950, 20075, 50)
    assert machine.simulate(plan) is None and machine.history(plan) is None   # only 10 earlier days


def test_seeded_runs_repeat_and_probabilities_add_up():
    machine = tm.TimeMachine(_sessions(30))
    day = machine.days[-1]
    entry = machine.sessions[day][10, 3]
    plan = tm.Plan(day, 10, 1, entry, entry - 30, entry + 45, 30)
    a, b = machine.simulate(plan, replays=500), machine.simulate(plan, replays=500)
    assert a == b
    assert abs(a["p_target"] + a["p_stop"] + a["p_neither"] - 1) < 1e-9
    assert a["verdict"] in ("FAVOURABLE", "COIN_FLIP", "UNFAVOURABLE")


def test_drifting_history_favours_the_drift_direction():
    machine = tm.TimeMachine(_sessions(40, drift=0.0006))
    day = machine.days[-1]
    entry, atr = machine.sessions[day][10, 3], machine.atrs[day][10]
    up = machine.run(tm.Plan(day, 10, 1, entry, entry - atr, entry + 1.5 * atr, atr), replays=800)
    down = machine.run(tm.Plan(day, 10, -1, entry, entry + atr, entry - 1.5 * atr, atr), replays=800)
    for name in ("iid60", "hist60"):
        assert up[name]["p_target"] > down[name]["p_target"]


def test_realised_uses_only_bars_after_the_decision():
    machine = tm.TimeMachine(_sessions(25))
    day = machine.days[-1]
    bars = machine.sessions[day]
    bars[:11, 1] = 1e9                                   # a huge high before/at the decision bar
    entry = bars[10, 3]
    outcome, _ = machine.realised(tm.Plan(day, 10, 1, entry, entry - 1e6, entry + 1e6, 30))
    assert outcome == tm.NEITHER
