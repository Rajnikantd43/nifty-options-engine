from datetime import datetime

import pytest

from research.codex_s1 import Bar, exits, outcome
from research.codex_s3 import price_at


def bar(clock, o=100, h=101, l=99, c=100):
    return Bar(datetime.fromisoformat(f'2024-10-01T{clock}:00+05:30'), o, h, l, c)


def test_entry_candle_cannot_trigger_exit():
    bars = [bar('09:45', h=120, l=80), bar('09:50')]
    assert exits(bars, 0, 1, 95, 110) is None


def test_stop_first_and_adverse_gap():
    bars = [bar('09:45'), bar('09:50', o=90, h=115, l=89)]
    assert exits(bars, 0, 1, 95, 110)[1:] == (90, 'STOP')


def test_cost_uses_elapsed_time_across_missing_bars():
    bars = [bar('09:45'), bar('10:45', h=111)]
    trade = outcome('2024-10-01', bars, 0, 1, 95, 110)
    assert trade['hours'] == 1
    assert trade['net'] == pytest.approx(1)


def test_option_lookup_rejects_future_and_previous_session(tmp_path):
    path = tmp_path / 'prices.csv'
    path.write_text('timestamp,close\n2024-09-30T09:45:00+05:30,50\n'
                    '2024-10-01T09:50:00+05:30,70\n')
    assert price_at(path, bar('09:45').start) is None
    assert price_at(path, bar('09:50').start)[1] == 70
