"""F3 order-flow recorder: extraction, isolation from trading, failure containment. No network."""

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from app.market_data import orderflow_recorder as of
from app.utils.time_utils import IST

KEY = "NSE_FO|48704"
NOW = datetime(2026, 10, 13, 9, 20, tzinfo=IST)


def frame(key=KEY, ltp=22400.0):
    return {"feeds": {key: {"fullFeed": {"marketFF": {
        "ltpc": {"ltp": ltp, "ltt": 1760327400000, "ltq": 65, "cp": 22380.0},
        "marketLevel": {"bidAskQuote": [{"bidQ": 650, "bidP": 22399.9, "askQ": 325, "askP": 22400.0},
                                        {"bidQ": 1300, "bidP": 22399.8, "askQ": 975, "askP": 22400.1}]},
        "vtt": 123456, "oi": 9876543.0, "atp": 22390.5, "tbq": 450000.0, "tsq": 520000.0}}}}}


def test_record_keeps_depth_and_aggregate_queues():
    record = of.record_from_feed(NOW, frame()["feeds"][KEY])
    assert record["ltp"] == 22400.0 and record["ltq"] == 65 and record["vtt"] == 123456
    assert record["tbq"] == 450000.0 and record["tsq"] == 520000.0
    assert record["depth"][0] == [650, 22399.9, 325, 22400.0] and len(record["depth"]) == 2


def test_only_the_futures_key_is_recorded_and_written(tmp_path):
    recorder = of.OrderFlowRecorder(KEY, root=tmp_path)
    recorder.start()
    recorder.on_frame(NOW, frame(key="NSE_INDEX|Nifty 50"))
    recorder.on_frame(NOW, frame())
    recorder.on_frame(NOW + timedelta(seconds=1), frame(ltp=22401.0))
    recorder.close()
    lines = (tmp_path / "2026-10-13" / "NSE_FO_48704.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["ltp"] for line in lines] == [22400.0, 22401.0]
    assert recorder.status()["written"] == 2 and recorder.status()["enabled"] is True


def test_full_queue_drops_instead_of_blocking(monkeypatch):
    monkeypatch.setattr(of, "QUEUE_MAX", 1)
    recorder = of.OrderFlowRecorder(KEY)            # writer not started: queue fills
    recorder.on_frame(NOW, frame())
    recorder.on_frame(NOW, frame())
    assert recorder.stats["queued"] == 1 and recorder.stats["dropped"] == 1


def test_malformed_frames_never_raise():
    recorder = of.OrderFlowRecorder(KEY)
    recorder.on_frame(NOW, {"feeds": "garbage"})
    recorder.on_frame(NOW, {"feeds": {KEY: {"ltpc": {"ltp": 1}}}})        # not a full-mode frame
    assert recorder.stats["queued"] == 0 and recorder.stats["errors"] <= 1


def test_disk_failure_disables_recording_only(tmp_path):
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("x")
    recorder = of.OrderFlowRecorder(KEY, root=blocker)
    recorder.start()
    recorder.on_frame(NOW, frame())
    recorder.close()
    assert recorder.enabled is False and recorder.stats["errors"] == 1
    recorder.on_frame(NOW, frame())                 # silently ignored afterwards
    assert recorder.stats["queued"] == 1


def test_front_month_selection_rolls_and_ignores_other_indices():
    def row(key, symbol, day):
        return {"segment": "NSE_FO", "instrument_type": "FUT", "underlying_symbol": symbol,
                "instrument_key": key, "trading_symbol": key,
                "expiry": int(datetime(2026, 10, day, 15, 30, tzinfo=IST).timestamp() * 1000), "lot_size": 65}
    rows = [row("BANK", "BANKNIFTY", 27), row("OCT", "NIFTY", 27), row("NOV", "NIFTY", 30),
            {"segment": "NSE_FO", "instrument_type": "CE", "underlying_symbol": "NIFTY"}]
    assert of.front_month_future(rows, NOW)["instrument_key"] == "OCT"
    late = datetime(2026, 10, 25, 9, 20, tzinfo=IST)               # within 3 days of OCT expiry
    assert of.front_month_future(rows, late)["instrument_key"] == "NOV"


def test_build_never_raises(tmp_path, monkeypatch):
    settings = SimpleNamespace(storage=SimpleNamespace(data_path=lambda: tmp_path))
    monkeypatch.setattr(of, "_load_master", lambda now: (_ for _ in ()).throw(OSError("offline")))
    recorder, reason = of.build(settings, NOW)
    assert recorder is None and "OSError" in reason
    (tmp_path / of.OFF_FILE).write_text("")
    assert of.build(settings, NOW) == (None, "disabled by ORDERFLOW_OFF")


def test_runner_keeps_futures_ticks_out_of_market_state():
    from app.engine.runner import Runner
    seen = []
    stub = SimpleNamespace(orderflow=SimpleNamespace(instrument_key=KEY),
                           state=SimpleNamespace(on_tick=seen.append))
    Runner._on_tick(stub, SimpleNamespace(instrument_key=KEY))
    Runner._on_tick(stub, SimpleNamespace(instrument_key="NSE_INDEX|Nifty 50"))
    assert [t.instrument_key for t in seen] == ["NSE_INDEX|Nifty 50"]


def test_a_failing_recorder_hook_never_stops_ticks_reaching_the_engine(monkeypatch):
    from app.broker import websocket_feed as wf
    from app.config.settings import Settings
    monkeypatch.setattr(wf, "decode_feed_response", lambda payload: frame(key="NSE_INDEX|Nifty 50"))
    delivered = []

    def broken_hook(received_at, response):
        raise RuntimeError("recorder bug")

    feed = wf.MarketFeed(Settings(), client=None, on_tick=delivered.append, on_frame=broken_hook)
    feed._handle_message(None, b"\x00")
    assert [t.instrument_key for t in delivered] == ["NSE_INDEX|Nifty 50"]
