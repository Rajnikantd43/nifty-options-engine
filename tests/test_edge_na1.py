"""NA1 evaluator on SYNTHETIC fixtures. These prices are invented to test code, not markets."""

import csv
import json
from datetime import date, timedelta

import pytest

from research.edge_dec23 import na1
from research.edge_dec23.model import net_rupees

BARS = list(na1.clocks("09:15", "15:25", 5))


def weekdays(n, start=date(2025, 1, 1)):
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def quiet(names, move=0.004):
    """Every session opens at 24,000 and then trades `move` above its open."""
    return {d: {c: (24000.0, 24000 * (1 + move)) for c in BARS} for d in names}


def with_signal(n=20):
    """Last session: breaks out at the 11:00 close, falls back inside at the 12:30 close."""
    names = weekdays(n)
    days = quiet(names)
    day = names[-1]
    for c in BARS:
        inside = not "10:55" <= c < "12:25"
        close = 24050.0 if inside else 24250.0
        days[day][c] = (close, close)
    days[day]["11:00"] = (24260.0, 24250.0)
    days[day]["12:30"] = (24100.0, 24050.0)
    return days, day


def test_hand_calculated_trade():
    days, day = with_signal()
    t = [x for x in na1.trades(days, na1.STAGE_A) if x["day"] == day]
    # previous close 24,096; upper = 24,096 x 1.004 = 24,192.4; 24,250 is above it
    assert [(x["side"], x["decided"], x["exit"]) for x in t] == [(1, "11:00", "12:30")]
    assert t[0]["points"] == pytest.approx((24100 - 24260) * 25000 / 24250)


def test_later_bars_do_not_change_the_entry():
    days, day = with_signal()
    for c in BARS:
        if c >= "11:00":
            days[day][c] = (20000.0, 20000.0)
    t = na1.trades(days, na1.STAGE_A)[-1]
    assert (t["day"], t["side"], t["decided"]) == (day, 1, "11:00")


def test_missing_decision_bar_means_no_trade():
    days, day = with_signal()
    del days[day]["10:25"]
    assert all(x["day"] != day for x in na1.trades(days, na1.STAGE_A))


def test_reserved_period_is_refused(tmp_path):
    with pytest.raises(ValueError):
        na1.trades({}, ("2026-10-01", "2026-10-12"))
    (tmp_path / "index").mkdir()
    (tmp_path / "index" / "NIFTY_5m_2026-10.csv").write_text(
        "timestamp,open,high,low,close\n2026-10-09T09:15:00+05:30,1,1,1,1\n2026-10-12T09:15:00+05:30,1,1,1,1\n")
    assert list(na1.read_index(tmp_path)) == ["2026-10-09"]


def write_option(root, expiry, kind, strike, day, prints):
    folder = root / "options" / expiry
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / f"{kind}_{strike}.csv", "w", newline="", encoding="utf-8") as handle:
        w = csv.writer(handle)
        w.writerow(("timestamp", "open", "high", "low", "close", "volume", "oi"))
        for clock, (o, c, v) in prints.items():
            w.writerow((f"{day}T{clock}:00+05:30", o, max(o, c), min(o, c), c, v, 0))


@pytest.fixture
def option_world(tmp_path):
    days, day = with_signal()
    expiry = (date.fromisoformat(day) + timedelta(days=2)).isoformat()
    (tmp_path / "options").mkdir()
    (tmp_path / "options" / "expiries.json").write_text(json.dumps([day, expiry]))
    return tmp_path, na1.trades(days, na1.STAGE_A)[-1], expiry


def test_option_net_uses_next_expiry_and_real_prints(option_world):
    root, trade, expiry = option_world
    write_option(root, expiry, "CE", 24250, trade["day"], {"11:00": (150, 155, 9), "12:30": (170, 1, 9)})
    assert na1.price(trade, na1.Options(root), 1) == pytest.approx(float(net_rupees(150, 170, 65)))


def test_no_print_is_unpriced_not_zero(option_world):
    root, trade, expiry = option_world
    write_option(root, expiry, "CE", 24250, trade["day"], {"11:00": (150, 155, 9), "12:30": (170, 170, 0)})
    assert na1.price(trade, na1.Options(root), 1) is None
    assert na1.price(trade, na1.Options(root), -1) is None


def test_loss_stop_sells_on_the_next_bar(option_world):
    root, trade, expiry = option_world
    # 150 -> 103 is Rs 3,055 down on one lot
    write_option(root, expiry, "CE", 24250, trade["day"],
                 {"11:00": (150, 149, 9), "11:05": (149, 103, 9), "11:10": (101, 160, 9), "12:30": (200, 200, 9)})
    assert na1.price(trade, na1.Options(root), 1) == pytest.approx(float(net_rupees(150, 101, 65)))


def test_small_sample_is_inconclusive_and_stage_b_stays_closed(tmp_path):
    (tmp_path / "index").mkdir()
    days, _ = with_signal()
    with open(tmp_path / "index" / "NIFTY_5m_2025-01.csv", "w", newline="", encoding="utf-8") as handle:
        w = csv.writer(handle)
        w.writerow(("timestamp", "open", "high", "low", "close"))
        for d, bars in days.items():
            for c, (o, x) in bars.items():
                w.writerow((f"{d}T{c}:00+05:30", o, max(o, x), min(o, x), x))
    assert na1.main([str(tmp_path)])["verdict"] == "INCONCLUSIVE"
    with pytest.raises(SystemExit):
        na1.main([str(tmp_path), "--stage-b"])


def test_no_network_or_order_code_in_the_study():
    text = "".join(p.read_text(encoding="utf-8") for p in na1.Path(na1.__file__).parent.glob("*.py"))
    for word in ("requests", "urllib", "socket", "app.broker", "app.live", "app.execution", "place_order"):
        assert word not in text
