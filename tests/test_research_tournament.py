from research.lab.tournament import FAMILIES, _classify_trade, _summarise
from research.screen import Day
from research.screen_round4 import s11, s12


def make_day(entry_bar, retest_bar=None, exit_bar=None):
    clocks = ["09:15", "09:20", "09:25", "09:30", "09:35", "09:40",
              "09:45", "09:50", "09:55"]
    bars = [(f"2024-01-02T{clock}:00+05:30", 100, 105, 95, 100) for clock in clocks[:6]]
    bars.append((f"2024-01-02T09:45:00+05:30", *entry_bar))
    bars.append((f"2024-01-02T09:50:00+05:30", *(retest_bar or (104, 108, 103.5, 106))))
    bars.append((f"2024-01-02T09:55:00+05:30", *(exit_bar or (106, 113, 99, 100))))
    return Day("2024-01-02", bars, [4.0] * len(bars), [100.0] * len(bars), 100.0, 10.0, False)


def test_registered_tournament_families_are_distinct_existing_rules():
    assert FAMILIES["TC-A-RETEST"]["rule"].endswith("s12")
    assert FAMILIES["TC-C-REVERSAL"]["rule"].endswith("s11")
    assert FAMILIES["TC-A-RETEST"]["entry"] != FAMILIES["TC-C-REVERSAL"]["entry"]


def test_retest_and_failed_breakout_rules_produce_distinct_directions():
    continuation = s12(make_day((106, 108, 104.5, 107)))
    reversal = s11(make_day((104, 106, 102, 104.5)))

    assert isinstance(continuation, dict) and continuation["direction"] == "LONG"
    assert isinstance(reversal, dict) and reversal["direction"] == "SHORT"


def test_summary_labels_underlying_points_and_ci_requires_week_floor():
    result = _summarise([{"day": "2024-01-02", "time": "09:45", "net": -4.0,
                          "R": -0.2, "risk": 20.0, "how": "TIME"}], "fixture")

    assert result["mean_net_points"] == -4.0
    assert result["net_ci95"] is None
    assert result["bootstrap_status"] == "INCONCLUSIVE"