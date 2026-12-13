"""Order-flow bar features: signed volume, resets, torn lines and gaps."""

import json

from research import orderflow_bars as ob

DAY = "2026-10-13"


def frame(clock, vtt, ltp, bid=100.0, ask=101.0, tbq=10, tsq=30, oi=1000):
    return {"recv": f"{DAY}T{clock}+05:30", "ltp": ltp, "vtt": vtt, "oi": oi, "tbq": tbq, "tsq": tsq,
            "depth": [[5, bid, 15, ask]] * 5}


def write(tmp_path, monkeypatch, frames, tail=""):
    monkeypatch.setattr(ob, "TICKS", tmp_path)
    folder = tmp_path / DAY
    folder.mkdir()
    (folder / "NSE_FO_48704.jsonl").write_text(
        "\n".join(json.dumps(f) for f in frames) + "\n" + tail, encoding="utf-8")


def test_volume_is_signed_against_the_previous_quote(tmp_path, monkeypatch):
    write(tmp_path, monkeypatch, [
        frame("09:15:01", 0, 100.5),
        frame("09:15:02", 10, 101.0),      # at the ask -> buy 10
        frame("09:15:03", 14, 100.0),      # at the bid -> sell 4
        frame("09:15:04", 14, 100.0),      # no volume
    ], tail='{"recv": "2026-10-13T09:15:05')          # torn last line is skipped
    bar = ob.bars(DAY)[0]
    assert bar["vol"] == 14 and bar["delta_est"] == 6 and bar["delta_ratio"] == round(6 / 14, 3)
    assert bar["book_imb"] == -0.5 and bar["top5_imb"] == -0.5 and bar["spread_med"] == 1.0
    assert bar["frames"] == 4


def test_a_cumulative_volume_reset_is_not_counted_and_gaps_are_reported(tmp_path, monkeypatch):
    write(tmp_path, monkeypatch, [
        frame("09:20:00", 500, 100.0),
        frame("09:20:01", 100, 101.0),     # vtt went backwards (feed restart): ignored
        frame("09:21:30", 110, 101.0),     # 89 s gap, then +10 at the ask
    ])
    bar = ob.bars(DAY)[0]
    assert bar["vol"] == 10 and bar["delta_est"] == 10 and bar["max_gap_s"] == 89.0


def test_frames_outside_the_session_are_ignored(tmp_path, monkeypatch):
    write(tmp_path, monkeypatch, [frame("09:05:00", 0, 100.0), frame("09:14:59", 50, 101.0),
                                  frame("09:15:00", 60, 101.0)])
    assert [b["time"] for b in ob.bars(DAY)] == ["09:15"]


def test_the_recorded_future_is_found_after_a_roll(tmp_path, monkeypatch):
    monkeypatch.setattr(ob, "TICKS", tmp_path)
    folder = tmp_path / DAY
    folder.mkdir()
    (folder / "NSE_FO_99999.jsonl").write_text(json.dumps(frame("09:15:01", 0, 100.0)) + "\n" +
                                                json.dumps(frame("09:15:02", 5, 101.0)) + "\n", encoding="utf-8")
    assert ob.recorded_token(DAY) == "NSE_FO_99999" and ob.bars(DAY)[0]["vol"] == 5
