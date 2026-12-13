"""Market-intelligence foundation: config isolation, store, budget, calendar, collector.

All tests use mocked data and temporary directories. No network access.
"""

import json
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from app.utils.time_utils import IST
from intel import config as intel_config
from intel.budget import ApiBudget
from intel.collector import Collector, build_sources
from intel.config import IntelConfig, IntelConfigError, SourceConfig, parse
from intel.sources import calendar as cal
from intel.store import (
    FIELDS, IntelStore, QuietWindowError, RecordError, checksum, make_record,
)

ROOT = Path(__file__).resolve().parents[1]
NOON = datetime(2026, 10, 12, 12, 0, tzinfo=IST)


def at(h, m, s=0):
    return datetime(2026, 10, 12, h, m, s, tzinfo=IST)


def record(record_id="r1", payload=None, when=NOON, **kw):
    return make_record("test", record_id, payload if payload is not None else {"v": 1},
                       observed_at=when, collected_at=when, **kw)


# ------------------------------------------------------------------ config

def test_shipped_config_is_valid_and_disabled():
    cfg = intel_config.load_config()
    assert cfg.enabled is False                   # collection off until approved
    assert cfg.sources["calendar"].network is False
    assert Path(cfg.sources["calendar"].file).exists()


@pytest.mark.parametrize("document,message", [
    ({"surprise": 1}, "unknown keys"),
    ({"quiet_window": {"start": "09:30:00", "end": "09:31:00"}}, "must cover"),
    ({"quiet_window": {"start": "09:29:30", "end": "09:30:30"}}, "must cover"),
    ({"sources": {"x": {"network": True, "max_calls_per_day": 0}}}, "budget"),
    ({"sources": {"x": {"enabled": "yes"}}}, "true or false"),
    ({"poll_interval_seconds": 1}, "integer"),
    ({"stop_file": "..\\evil"}, "bare file name"),
])
def test_invalid_config_is_rejected(document, message):
    with pytest.raises(IntelConfigError, match=message):
        parse(document)


def test_config_is_isolated_from_trading_settings(tmp_path, monkeypatch):
    """A broken intel config cannot affect trading settings, and vice versa."""
    from app.config.settings import ConfigurationError, load_settings
    bad = tmp_path / "intel_config.json"
    bad.write_text("{not json", encoding="utf-8")
    with pytest.raises(IntelConfigError):
        intel_config.load_config(bad)
    assert load_settings().enable_live_trading is False      # trading settings unaffected
    # A broken trading environment makes trading settings fail to load...
    monkeypatch.setenv("ENABLE_LIVE_TRADING", "maybe")
    with pytest.raises(ConfigurationError):
        load_settings()
    # ...but the intel configuration does not read it and still loads.
    assert intel_config.load_config().enabled is False


# ------------------------------------------------------------------- store

def test_records_follow_the_schema_and_keep_missing_values_missing():
    r = record(source_time=None, available_at=None)
    assert set(r) == set(FIELDS)
    assert r["source_time"] is None and r["available_at"] is None
    assert r["freshness"] == {"age_seconds": None, "state": "UNKNOWN"}
    assert r["payload_sha256"] == checksum({"v": 1}) and r["schema_version"] == 2
    assert r["collection_mode"] == "MANUAL" and r["pit_eligible"] is False


@pytest.mark.parametrize("kwargs", [
    {"observed_at": datetime(2026, 10, 12, 12, 0)},                 # naive
    {"source_time": "2026-10-12 12:00"},                            # naive string
    {"status": "MAYBE"},
])
def test_invalid_records_are_refused(kwargs):
    base = dict(observed_at=NOON, collected_at=NOON)
    base.update(kwargs)
    with pytest.raises(RecordError):
        make_record("test", "r", {}, **base)


def test_oversized_payload_is_refused():
    with pytest.raises(RecordError, match="exceeds"):
        record(payload={"text": "x" * 20_000})


def test_freshness_states():
    assert record(source_time=NOON - timedelta(seconds=30), stale_after_seconds=60)["freshness"]["state"] == "FRESH"
    assert record(source_time=NOON - timedelta(seconds=90), stale_after_seconds=60)["freshness"]["state"] == "STALE"
    assert record(source_time=NOON + timedelta(days=3))["freshness"]["state"] == "SCHEDULED"


def test_store_is_append_only_and_deduplicates(tmp_path):
    store = IntelStore(tmp_path)
    assert store.append(record("a")) is True
    path = tmp_path / "test" / "2026-10-12.jsonl"
    first = path.read_bytes()
    assert store.append(record("a")) is False                       # duplicate
    assert store.append(record("b")) is True
    assert path.read_bytes().startswith(first)                      # nothing rewritten
    assert len(list(store.read("test"))) == 2


def test_changed_content_is_a_new_revision(tmp_path):
    store = IntelStore(tmp_path)
    store.append(record("a", {"v": 1}))
    store.append(record("a", {"v": 2}))
    revs = store.revisions("test", "a")
    assert [r["payload"]["v"] for r in revs] == [1, 2]
    assert revs[0]["revision"] != revs[1]["revision"]
    assert store.latest("test", "a")["payload"]["v"] == 2


def test_dedup_index_survives_a_restart(tmp_path):
    IntelStore(tmp_path).append(record("a"))
    assert IntelStore(tmp_path).append(record("a")) is False


def test_crash_torn_line_is_skipped_and_fenced(tmp_path):
    store = IntelStore(tmp_path)
    store.append(record("a"))
    path = tmp_path / "test" / "2026-10-12.jsonl"
    with open(path, "ab") as handle:
        handle.write(b'{"source": "test", "record_id": "torn"')      # crash mid-write
    fresh = IntelStore(tmp_path)
    assert fresh.append(record("b")) is True
    ids = [r["record_id"] for r in fresh.read("test")]
    assert ids == ["a", "b"] and fresh.corrupt_lines == 1


def test_store_refuses_writes_in_the_quiet_window(tmp_path):
    cfg = IntelConfig()
    store = IntelStore(tmp_path, quiet_guard=cfg.in_quiet_window)
    with pytest.raises(QuietWindowError):
        store.append(record("a", when=at(9, 30)), now=at(9, 30))
    assert not (tmp_path / "test").exists()


@pytest.mark.parametrize("moment,quiet", [
    (at(9, 29, 29), False), (at(9, 29, 30), True), (at(9, 30, 0), True),
    (at(9, 31, 0), True), (at(9, 31, 1), False)])
def test_quiet_window_boundaries(moment, quiet):
    assert IntelConfig().in_quiet_window(moment) is quiet


# ------------------------------------------------------------------ budget

def test_budget_caps_calls_and_survives_restart(tmp_path):
    path = tmp_path / "b.json"
    budget = ApiBudget(path, max_calls_per_day=2, min_spacing_seconds=1)
    assert budget.allow(NOON)[0]
    budget.reserve(NOON)
    assert budget.allow(NOON + timedelta(seconds=0.5)) == (False, "minimum spacing not reached")
    budget.reserve(NOON + timedelta(seconds=2))
    again = ApiBudget(path, max_calls_per_day=2, min_spacing_seconds=1)  # restart
    assert again.allow(NOON + timedelta(seconds=10)) == (False, "daily budget exhausted")
    assert again.allow(NOON + timedelta(days=1))[0]                       # new day


def test_unreadable_budget_fails_closed(tmp_path):
    path = tmp_path / "b.json"
    path.write_text("{garbage", encoding="utf-8")
    assert ApiBudget(path, 5, 1).allow(NOON) == (False, "budget file unreadable")


# ---------------------------------------------------------------- calendar

def test_shipped_calendar_validates_and_has_no_invented_times():
    events = cal.load_events(ROOT / "intel" / "calendar_events.csv")
    assert {e["category"] for e in events} >= {"RBI_MPC", "IN_CPI", "IN_GDP", "FOMC",
                                                "US_CPI", "US_EMPLOYMENT"}
    for e in events:
        assert e["source_url"].startswith("https://")
        if e["time_status"] == "NOT_PUBLISHED":
            assert e["scheduled_at"] is None
    us_cpi = next(e for e in events if e["event_id"] == "US_CPI_2026-11-10")
    assert us_cpi["scheduled_at"].isoformat() == "2026-11-10T08:30:00-05:00"   # EST, after DST
    fomc = next(e for e in events if e["event_id"] == "FOMC_2026-10-28")
    assert fomc["scheduled_at"].utcoffset() == timedelta(hours=-4)               # EDT


def _write(tmp_path, rows, header=None):
    header = header or ",".join(cal.REQUIRED)
    path = tmp_path / "c.csv"
    path.write_text(header + "\n" + "\n".join(rows) + "\n", encoding="utf-8")
    return path


GOOD = ("E1,US_CPI,US,CPI,2026-11-10,08:30,America/New_York,OFFICIAL,CONFIRMED,BLS,"
        "https://www.bls.gov/x,2026-10-10,me,")


def test_calendar_rejects_forecast_columns(tmp_path):
    path = _write(tmp_path, [GOOD + ",3.1"], ",".join(cal.REQUIRED) + ",consensus")
    with pytest.raises(cal.CalendarError, match="consensus"):
        cal.load_events(path)


@pytest.mark.parametrize("row,message", [
    (GOOD + "\n" + GOOD, "duplicated"),
    (GOOD.replace("US_CPI,US", "MOON,US"), "category"),
    (GOOD.replace("America/New_York", "Mars/Base"), "timezone"),
    (GOOD.replace("https://", "http://"), "https"),
    (GOOD.replace("08:30,America/New_York,OFFICIAL", ",America/New_York,OFFICIAL"), "NOT_PUBLISHED"),
    (GOOD.replace("2026-11-10", "10/11/2026"), "YYYY-MM-DD"),
])
def test_calendar_rejects_bad_rows(tmp_path, row, message):
    with pytest.raises(cal.CalendarError, match=message):
        cal.load_events(_write(tmp_path, [row]))


def test_calendar_records_carry_provenance_and_revisions(tmp_path):
    path = _write(tmp_path, [GOOD])
    store = IntelStore(tmp_path / "store")
    for r in cal.CalendarSource(path).poll(NOON):
        store.append(r)
    first = store.latest("calendar", "E1")
    assert first["provenance"]["source_url"] == "https://www.bls.gov/x"
    assert first["available_at"] is None and first["freshness"]["state"] == "SCHEDULED"
    path.write_text(path.read_text().replace("CPI,2026", "CPI revised,2026"), encoding="utf-8")
    for r in cal.CalendarSource(path).poll(NOON + timedelta(hours=1)):
        store.append(r, now=NOON + timedelta(hours=1))
    assert len(store.revisions("calendar", "E1")) == 2


# --------------------------------------------------------------- collector

class FakeNetworkSource:
    name, network = "net", True

    def __init__(self, fail=False):
        self.calls, self.fail = 0, fail

    def poll(self, now):
        self.calls += 1
        if self.fail:
            raise TimeoutError("secret-body-must-not-leak")
        return [make_record("net", f"q{self.calls}", {"price": 1.0}, observed_at=now,
                            collected_at=now, source_time=now)]


def collector_for(tmp_path, sources, clock, **source_kw):
    # Phase 1 semantics: the network pause equals the quiet window here; the
    # wider Phase 2 pause is tested in tests/test_intel_phase2.py.
    cfg = IntelConfig(enabled=True, data_dir=tmp_path, sources={
        s.name: SourceConfig(name=s.name, enabled=True, interval_seconds=10,
                             network=s.network, **source_kw.get(s.name, {})) for s in sources},
        network_pause_start=IntelConfig().quiet_start, network_pause_end=IntelConfig().quiet_end)
    return Collector(cfg, sources, clock=clock, sleeper=lambda s: None)


def test_collector_starts_writes_status_and_stops_cleanly(tmp_path):
    source = FakeNetworkSource()
    c = collector_for(tmp_path, [source], lambda: NOON,
                      net={"max_calls_per_day": 5, "min_call_spacing_seconds": 1})
    assert c.run(max_cycles=1) == 0
    status = json.loads((tmp_path / "collector_status.json").read_text())
    assert status["state"] == "STOPPED" and status["stats"]["written"] == 1
    assert c.lock.handle is None                                    # lock released


def test_only_one_collector_can_run(tmp_path):
    first = collector_for(tmp_path, [], lambda: NOON)
    assert first.lock.acquire()
    try:
        assert collector_for(tmp_path, [], lambda: NOON).run(max_cycles=1) == 1
    finally:
        first.lock.release()


def test_stop_file_ends_the_loop(tmp_path):
    (tmp_path / "STOP").write_text("x")
    c = collector_for(tmp_path, [FakeNetworkSource()], lambda: NOON,
                      net={"max_calls_per_day": 5, "min_call_spacing_seconds": 1})
    assert c.run() == 0 and c.stats["polls"] == 0


def test_no_request_and_no_write_during_the_quiet_window(tmp_path):
    source = FakeNetworkSource()
    now = [at(9, 29, 45)]
    c = collector_for(tmp_path, [source], lambda: now[0],
                      net={"max_calls_per_day": 5, "min_call_spacing_seconds": 1})
    c.run_once()                                                     # inside the window
    assert source.calls == 0 and not (tmp_path / "net").exists()
    assert not (tmp_path / "_budget").exists()                       # budget untouched too
    now[0] = at(9, 31, 2)
    c.run_once()                                                     # after the window
    assert source.calls == 1


def test_run_loop_sleeps_through_the_window_then_polls(tmp_path):
    source = FakeNetworkSource()
    now = [at(9, 29, 40)]
    slept = []

    def sleeper(seconds):                                            # time advances while asleep
        slept.append(seconds)
        now[0] = now[0] + timedelta(seconds=seconds)
    c = collector_for(tmp_path, [source], lambda: now[0],
                      net={"max_calls_per_day": 5, "min_call_spacing_seconds": 1})
    c._sleep = sleeper
    assert c.run(max_cycles=1) == 0
    assert source.calls == 1 and c.stats["skipped_quiet"] >= 1
    first_poll = datetime.fromisoformat(c.source_status["net"]["at"])
    assert first_poll > at(9, 31, 0)                                 # never inside the window


def test_budget_blocks_requests_before_they_are_made(tmp_path):
    source = FakeNetworkSource()
    now = [NOON]
    c = collector_for(tmp_path, [source], lambda: now[0],
                      net={"max_calls_per_day": 2, "min_call_spacing_seconds": 1})
    for step in range(5):
        now[0] = NOON + timedelta(seconds=20 * step)
        c.run_once()
    assert source.calls == 2 and c.stats["skipped_budget"] == 3


def test_source_failure_is_recorded_without_leaking_details(tmp_path):
    c = collector_for(tmp_path, [FakeNetworkSource(fail=True)], lambda: NOON,
                      net={"max_calls_per_day": 5, "min_call_spacing_seconds": 1})
    c.run_once()
    rows = list(c.store.read("net"))
    assert rows[0]["status"] == "UNAVAILABLE" and rows[0]["payload"] == {"error_type": "TimeoutError"}
    assert "secret-body" not in (tmp_path / "net" / "2026-10-12.jsonl").read_text()


def test_calendar_collection_is_idempotent_across_restarts(tmp_path):
    cfg = replace(intel_config.load_config(), enabled=True, data_dir=tmp_path)
    for _ in range(2):                                               # two processes
        Collector(cfg, build_sources(cfg), clock=lambda: NOON, sleeper=lambda s: None).run(max_cycles=1)
    events = cal.load_events(Path(cfg.sources["calendar"].file))
    assert len(list(IntelStore(tmp_path).read("calendar"))) == len(events)


def test_session_script_refuses_while_disabled(capsys):
    import importlib.util
    spec = importlib.util.spec_from_file_location("intel_session", ROOT / "scripts" / "intel_session.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.main([]) == 3
    assert "disabled" in capsys.readouterr().err
