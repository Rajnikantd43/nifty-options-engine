import csv
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import claude_desk_score as score  # noqa: E402
import claude_paper_guard as guard  # noqa: E402


DAY = "2026-10-13"


def _bars_csv(path, rows):
    with open(path, "w", newline="", encoding="utf-8") as fh:
        fh.write("timestamp,instrument_key,interval_minutes,open,high,low,close,volume,turnover,tick_count,closed\n")
        for stamp, close in rows:
            fh.write(f"{stamp},NSE_INDEX|Nifty 50,5,{close},{close},{close},{close},0,0,0,true\n")


def test_due_window_uses_candle_that_ends_at_or_after_due():
    bars = [("10:20", 100.0), ("10:25", 200.0), ("10:30", 300.0)]
    # candle 10:25 covers 10:25-10:30, so a 10:28 due time falls in it, not in 10:30
    assert score.due_bar(bars, "10:28") == ("10:25", 200.0, True)
    # 10:30 due time is covered by the 10:25 candle (ends 10:30 exactly)
    assert score.due_bar(bars, "10:30") == ("10:25", 200.0, True)


def test_call_due_after_cutoff_is_unresolved():
    bars = [("15:05", 22694.5), ("15:10", 22699.25), ("15:15", 22702.05)]
    call = {"made_at_ist": "14:18", "due_ist": "15:18", "direction": "UP",
            "price_at_call": "22582.35", "range_low": "22560", "range_high": "22630"}
    res = score.score_call(call, bars)
    assert res["direction_result"] == "UNRESOLVED"
    assert res["in_range_result"] == "UNRESOLVED"


def test_call_whose_due_time_is_not_yet_in_the_store_is_pending():
    bars = [("09:25", 22686.95)]
    call = {"made_at_ist": "09:31", "due_ist": "10:31", "direction": "SIDEWAYS",
            "price_at_call": "22686.95", "range_low": "22650", "range_high": "22730"}
    res = score.score_call(call, bars)
    assert res["direction_result"] == "PENDING"
    assert score.summarise([res])["pending"] == 1
    assert score.summarise([res])["unresolved"] == 0


def test_call_due_before_cutoff_is_scored():
    bars = [("15:05", 22694.5)]
    call = {"made_at_ist": "14:08", "due_ist": "15:08", "direction": "UP",
            "price_at_call": "22563.4", "range_low": "22545", "range_high": "22605"}
    res = score.score_call(call, bars)
    assert res["price_at_due"] == "22694.50"
    assert res["direction_result"] == "RIGHT"
    assert res["in_range_result"] == "NO"


@pytest.mark.parametrize("direction,move,expected", [
    ("UP", 10.5, "RIGHT"), ("UP", 10.0, "WRONG"), ("DOWN", -10.5, "RIGHT"),
    ("DOWN", -10.0, "WRONG"), ("SIDEWAYS", 25.0, "RIGHT"), ("SIDEWAYS", -25.5, "WRONG"),
])
def test_direction_thresholds(direction, move, expected):
    assert score.classify(direction, move) == expected


def test_load_bars_filters_to_one_day(tmp_path):
    path = tmp_path / "candles_5m.csv"
    _bars_csv(path, [("2026-10-08T10:15:00+05:30", 22000.0), ("2026-10-13T10:15:00+05:30", 22600.0)])
    assert score.load_bars(path, DAY) == [("10:15", 22600.0)]


def test_guard_allows_todays_trade_t5(tmp_path, monkeypatch):
    # T5 from the journal: 2 prior entries did not exist at 14:25, so this is the 2nd entry
    monkeypatch.setattr(guard, "DATA", tmp_path)
    (tmp_path / DAY).mkdir()
    (tmp_path / DAY / "claude_paper.csv").write_text(
        "recorded_at_ist,action\n10:30,ENTRY\n10:47,EXIT\n", encoding="utf-8")
    ok, reasons = guard.check_entry(DAY, "14:25", "LONG", 22590.2, 22560, 22651)
    assert ok, reasons


def test_guard_rejects_after_1430(tmp_path, monkeypatch):
    monkeypatch.setattr(guard, "DATA", tmp_path)
    ok, reasons = guard.check_entry(DAY, "14:31", "LONG", 22590.2, 22560, 22651)
    assert not ok
    assert any("after 14:30" in r for r in reasons)


def test_guard_rejects_fourth_entry(tmp_path, monkeypatch):
    monkeypatch.setattr(guard, "DATA", tmp_path)
    (tmp_path / DAY).mkdir()
    (tmp_path / DAY / "claude_paper.csv").write_text(
        "recorded_at_ist,action\n10:00,ENTRY\n11:00,ENTRY\n12:00,ENTRY\n", encoding="utf-8")
    ok, reasons = guard.check_entry(DAY, "13:00", "LONG", 22590.2, 22560, 22651)
    assert not ok
    assert any("entry limit" in r for r in reasons)


def test_guard_rejects_thin_reward_after_cost(tmp_path, monkeypatch):
    monkeypatch.setattr(guard, "DATA", tmp_path)
    # reward 30 - 9 = 21 < 1.5 x risk 20 = 30
    ok, reasons = guard.check_entry(DAY, "11:00", "LONG", 22500, 22480, 22530)
    assert not ok
    assert any("reward after cost" in r for r in reasons)


def test_guard_checks_short_sides(tmp_path, monkeypatch):
    monkeypatch.setattr(guard, "DATA", tmp_path)
    ok, _ = guard.check_entry(DAY, "11:00", "SHORT", 22500, 22530, 22440)
    assert ok
    ok, reasons = guard.check_entry(DAY, "11:00", "SHORT", 22500, 22480, 22440)
    assert not ok
    assert any("stop must be above entry" in r for r in reasons)
