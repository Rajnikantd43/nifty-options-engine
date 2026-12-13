"""Forward DW1/DW1b test: same definitions as the historical study; source days never counted."""

import csv
import json

import pytest

from research import forward_dw as fw

DAY = "2026-10-13"


def chain(call_oi, put_oi, prev_call=None, prev_put=None, vix=15.0, vix_change=0.5):
    strikes = []
    for k in range(-6, 7):
        s = 22500 + 50 * k
        strikes.append({"strike": s, "call": {"open_interest": call_oi, "previous_open_interest": prev_call},
                        "put": {"open_interest": put_oi, "previous_open_interest": prev_put}})
    return {"spot": 22500.0, "vix": vix, "vix_change": vix_change,
            "option_chain": {"expiry": "2026-10-19", "strikes": strikes}}


def seed(tmp_path, monkeypatch, base, now, day=DAY):
    monkeypatch.setattr(fw, "ROOT", tmp_path)
    d = tmp_path / "data" / day
    d.mkdir(parents=True)
    with open(d / "decision_inputs.csv", "w", newline="", encoding="utf-8") as h:
        w = csv.writer(h)
        w.writerow(["timestamp", "input_json"])
        w.writerow([f"{day}T09:20:02+05:30", json.dumps({"inputs": base})])
        w.writerow([f"{day}T09:45:02+05:30", json.dumps({"inputs": now})])
    with open(d / "candles_5m.csv", "w", newline="", encoding="utf-8") as h:
        w = csv.writer(h)
        w.writerow(["timestamp", "instrument_key", "open", "close"])
        for clock, price in (("09:15", 22500), ("09:40", 22480), ("10:40", 22450), ("15:05", 22400)):
            w.writerow([f"{day}T{clock}:00+05:30", fw.UNDERLYING, price, price])


def test_call_writing_gives_a_short_and_is_scored_in_that_direction(tmp_path, monkeypatch):
    seed(tmp_path, monkeypatch, chain(1000, 1000), chain(3000, 1100, prev_call=500, prev_put=1000, vix=15.6),
         )
    s = fw.score(DAY)
    assert s["status"] == "OK" and s["direction"] == -1 and s["direction_b"] == -1
    assert s["eod"] == 80.0 and s["m60"] == 30.0            # short: 22480 -> 22400 / 22450
    assert s["dw2"] is True and s["counted"] is True


def test_balanced_flow_gives_no_signal(tmp_path, monkeypatch):
    seed(tmp_path, monkeypatch, chain(1000, 1000), chain(1100, 1080, prev_call=1000, prev_put=1000))
    s = fw.score(DAY)
    assert s["direction"] == 0 and s["eod"] is None


def test_source_days_are_never_counted(tmp_path, monkeypatch):
    seed(tmp_path, monkeypatch, chain(1000, 1000), chain(3000, 1000), day="2026-10-12")
    assert fw.predict("2026-10-12")["counted"] is False


def test_missing_cycles_are_no_data_not_guesses(tmp_path, monkeypatch):
    monkeypatch.setattr(fw, "ROOT", tmp_path)
    (tmp_path / "data" / DAY).mkdir(parents=True)
    assert fw.predict(DAY)["status"] == "NO_DATA"


def test_ledger_is_append_only(tmp_path, monkeypatch):
    monkeypatch.setattr(fw, "OUT", tmp_path / "out")
    path = tmp_path / "out" / "x.csv"
    assert fw._append(path, {"day": DAY, "v": 1}) is True
    assert fw._append(path, {"day": DAY, "v": 2}) is False
    assert len(fw._rows(path)) == 1
