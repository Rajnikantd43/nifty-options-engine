"""Phase 3: holidays, schema checks, schema-based disabling, quality report and
the gated live-validation script.

All provider responses are fixtures. A passing test here shows the gating and
parsing logic; it says nothing about what live Upstox endpoints return.
"""

import gzip
import importlib.util
import json
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from app.utils.time_utils import IST
from intel import sessions
from intel.collector import Collector, build_sources
from intel.config import IntelConfig, SourceConfig
from intel.quality import build_report, to_markdown, write_report
from intel.schema_check import SchemaMismatch, check_candles, check_news, check_quote_row, describe
from intel.sources import calendar as cal, global_indices as gi, masters
from intel.store import IntelStore
from tests.test_intel_phase2 import (GIFT, GSPC, MASTER, N225, armed, candles, fake_client, ist, ms,
                                     news_payload, quote_payload, write_status)

ROOT = Path(__file__).resolve().parents[1]


# ================================================================ holidays

@pytest.mark.parametrize("venue,day,expected", [
    ("TSE", date(2026, 10, 12), False),          # Sports Day: Tokyo closed on Monday
    ("HKEX", date(2026, 10, 19), False),         # day following Chung Yeung
    ("HKEX", date(2026, 10, 12), True),
    ("NYSE", date(2026, 11, 26), False),         # Thanksgiving
    ("NYSE", date(2026, 11, 27), True),          # early close, still a session
    ("XETRA", date(2026, 12, 24), False),
    ("LSE", date(2026, 12, 28), False),          # Boxing Day substitute
    ("EURONEXT_PARIS", date(2026, 10, 13), True),
    ("NYSE", date(2026, 10, 10), False),         # Saturday
    ("TSE", date(2026, 12, 31), None),           # beyond verified coverage: UNKNOWN
    ("EURONEXT_PARIS", date(2027, 1, 4), None),  # 2027 not published yet
    ("NOWHERE", date(2026, 10, 13), None),
])
def test_trading_days_come_from_sourced_lists(venue, day, expected):
    assert sessions.is_trading_day(venue, day) is expected


def test_every_venue_entry_is_sourced_and_internally_consistent():
    data = sessions.load_holidays()
    assert set(gi.VENUE.values()) <= set(data)
    for info in data.values():
        assert info["source_url"].startswith("https://") and info["basis"]


def test_malformed_holiday_file_is_refused(tmp_path):
    bad = {"venues": {"X": {"covered_from": "2026-10-01", "covered_to": "2026-10-31", "basis": "B",
                            "source_url": "https://x", "closed": ["2026-12-25"]}}}
    path = tmp_path / "h.json"
    path.write_text(json.dumps(bad), encoding="utf-8")
    with pytest.raises(sessions.HolidayDataError, match="outside"):
        sessions.load_holidays(str(path))


def test_bar_dated_on_a_listed_closure_is_invalid_and_unknown_days_are_flagged():
    now = ist(2026, 10, 14, 9)
    records, _ = gi.daily_records(candles(("2026-10-12T00:00:00+05:30", 1, 2, 0.5, 1, 0),
                                          ("2026-10-13T00:00:00+05:30", 1, 2, 0.5, 1, 0)), N225, now)
    by_day = {r["payload"]["session_date"]: r for r in records}
    assert by_day["2026-10-12"]["status"] == "INVALID"
    assert "BAR_DATED_ON_LISTED_NON_TRADING_DAY" in by_day["2026-10-12"]["quality_flags"]
    assert by_day["2026-10-12"]["pit_eligible"] is False
    assert by_day["2026-10-13"]["status"] == "OK"
    assert "HOLIDAYS_GOVERNMENT_NATIONAL_HOLIDAYS" in by_day["2026-10-13"]["quality_flags"]
    late, _ = gi.daily_records(candles(("2026-12-31T00:00:00+05:30", 1, 2, 0.5, 1, 0)), N225,
                               ist(2027, 1, 2, 9))
    assert "TRADING_DAY_UNKNOWN" in late[0]["quality_flags"]


def test_backfill_completeness_uses_the_holiday_list():
    rows = [(f"2026-10-{d:02d}T00:00:00+05:30", 1, 2, 0.5, 1, 0) for d in (5, 6, 7, 8)]   # 9 Oct missing
    client, _ = fake_client((200, candles(*rows)))
    source = gi.GlobalIndicesSource(client, {})
    armed(client)
    summary = source.backfill(GSPC.key, date(2026, 10, 9), date(2026, 10, 5), ist(2026, 10, 12, 12))[-1]
    assert summary["payload"]["expected_sessions"] == 5
    assert summary["payload"]["missing_sessions"] == ["2026-10-09"]
    assert summary["payload"]["completeness"] == "INCOMPLETE"


# ============================================================ schema checks

def test_quote_schema_accepts_numeric_strings_and_rejects_missing_fields():
    good = {"instrument_token": "A|1", "last_price": 10.5, "last_trade_time": "1760000000000"}
    check_quote_row(good)
    with pytest.raises(SchemaMismatch, match="last_trade_time: missing"):
        check_quote_row({"instrument_token": "A|1", "last_price": 1})
    with pytest.raises(SchemaMismatch, match="ohlc"):
        check_quote_row(dict(good, ohlc=[1, 2]))


def test_candle_and_news_schemas():
    with pytest.raises(SchemaMismatch):
        check_candles({"status": "success", "data": {"candles": {"x": 1}}})
    with pytest.raises(SchemaMismatch):
        check_candles({"status": "success", "data": {"candles": [[1, 2, 3, 4, 5]]}})   # stamp not a string
    with pytest.raises(SchemaMismatch, match="heading"):
        check_news(news_payload(**{"K": [{"published_time": 1, "article_link": "https://x"}]}), ["K"])


def test_describe_reports_shape_never_values():
    shape = describe(quote_payload(GIFT.key, 25123.5, 1760000000000))
    text = json.dumps(shape)
    assert "25123.5" not in text and "number" in text and "GLOBAL_INDEX" not in text.replace("GLOBAL_INDEX:", "")


def test_unexpected_schema_disables_the_source_for_the_run(tmp_path):
    now = [ist(2026, 10, 12, 11)]
    broken = {"status": "success", "data": {"X": {"instrument_token": GIFT.key, "last_price": 1}}}
    client, transport = fake_client((200, broken), (200, broken))
    cfg = IntelConfig(enabled=True, data_dir=tmp_path, sources={"global_indices": SourceConfig(
        name="global_indices", enabled=True, network=True, interval_seconds=10, max_calls_per_day=50,
        min_call_spacing_seconds=1, options={"quote": [GIFT.key]})})
    collector = Collector(cfg, build_sources(cfg, client_factory=lambda n: client), clock=lambda: now[0],
                          sleeper=lambda s: None)
    collector.run_once()
    now[0] += timedelta(hours=1)
    collector.run_once()
    assert len(transport.calls) == 1                              # never polled again
    assert "last_trade_time" in collector.disabled["global_indices"]
    assert collector.source_status["global_indices"]["state"] == "DISABLED_SCHEMA"


# ========================================================== quality report

def test_quality_report_is_local_and_complete(tmp_path):
    from tests.test_intel_phase2 import populated_store
    populated_store(tmp_path)
    cfg = IntelConfig(enabled=False, data_dir=tmp_path, sources={
        "calendar": SourceConfig(name="calendar", enabled=True, file=str(ROOT / "intel" / "calendar_events.csv")),
        "global_indices": SourceConfig(name="global_indices", network=True, max_calls_per_day=300,
                                       interval_seconds=300)})
    (tmp_path / "_budget").mkdir()
    (tmp_path / "_budget" / "global_indices.json").write_text(
        json.dumps({"day": "2026-10-12", "calls": 4, "last_call_at": None}), encoding="utf-8")
    report = build_report(cfg, date(2026, 10, 12), ist(2026, 10, 12, 18))
    gidx = report["sources"]["global_indices"]
    assert gidx["records"] == 2 and gidx["by_status"] == {"OK": 2}           # two GIFT quotes that day
    assert report["budget"]["global_indices"] == {"calls": 4, "cap": 300, "enabled": False}
    assert report["window_isolation"]["quiet_window_writes"] == []
    assert report["s3"]["approved"] is True
    assert report["daily_bar_coverage"]["GLOBAL_INDEX|^N225"]["latest_expected_session"] == "2026-10-09"
    assert "Intel quality report 2026-10-12" in to_markdown(report)
    path = write_report(cfg, date(2026, 10, 12), ist(2026, 10, 12, 18))
    assert path.exists() and path.parent == tmp_path / "reports"


def test_collector_run_log_counts_restarts(tmp_path):
    cfg = IntelConfig(enabled=True, data_dir=tmp_path, sources={})
    for _ in range(2):
        Collector(cfg, [], clock=lambda: ist(2026, 10, 12, 11), sleeper=lambda s: None).run(max_cycles=1)
    from intel.quality import collector_runs
    runs = collector_runs(tmp_path, "2026-10-12")
    assert runs["starts"] == 2 and runs["stops"] == 2 and runs["restarts"] == 1


# ===================================================== live validation gate

def load_validator():
    spec = importlib.util.spec_from_file_location("intel_validate_live", ROOT / "scripts" / "intel_validate_live.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


GLOBAL_MASTER = [{"instrument_key": k, "name": i.master_name, "latency": "120 Seconds"}
                 for k, i in gi.CATALOG.items()]
NSE_MASTER = [{"segment": "NCD_FO", "instrument_type": "FUT", "trading_symbol": "USDINR FUT 16 OCT 26",
               "instrument_key": "NCD_FO|1084", "expiry": ms(ist(2026, 10, 16, 12)), "weekly": True},
              {"segment": "NCD_FO", "instrument_type": "FUT", "trading_symbol": "USDINR FUT 28 OCT 26",
               "instrument_key": "NCD_FO|1284", "expiry": ms(ist(2026, 10, 28, 12)), "weekly": False}]


def validator_for(tmp_path, clock, *responses, status_file=None):
    module = load_validator()
    for segment, rows in (("global", GLOBAL_MASTER), ("MCX", MASTER), ("NSE", NSE_MASTER)):
        body = gzip.compress(json.dumps(rows).encode())
        masters.save_master(tmp_path, segment, body, ist(2026, 10, 12, 8), rows)
    cfg = IntelConfig(data_dir=tmp_path, trading_status_file=status_file)
    client, transport = fake_client(*responses)
    return module, module.Validator(cfg, client=client, clock=clock, sleeper=lambda s: None), transport


def counter(tmp_path):
    path = tmp_path / "_budget" / "live_validation.json"
    return json.loads(path.read_text()) if path.exists() else None


def test_validation_refuses_on_a_weekend_or_in_the_pause_window(tmp_path):
    for moment in (ist(2026, 10, 10, 16, 30), ist(2026, 10, 12, 9, 27)):
        _, v, transport = validator_for(tmp_path, lambda m=moment: m)
        results = v.run([1, 2, 3, 4, 5, 6, 7])
        assert transport.calls == [] and counter(tmp_path) is None
        assert all(r["outcome"].startswith("NOT RUN") for r in results)


def test_validation_cancels_when_trading_is_unhealthy(tmp_path):
    now = ist(2026, 10, 12, 10)
    status = tmp_path / "runtime_status.json"
    write_status(status, now, feed="RECONNECTING")
    _, v, transport = validator_for(tmp_path, lambda: now, status_file=status)
    assert "cancelled" in v.run([3])[0]["outcome"] and transport.calls == []


def test_validation_selects_identities_from_the_stored_master(tmp_path):
    now = ist(2026, 10, 12, 10)
    module, v, _ = validator_for(tmp_path, lambda: now)
    results = v.run([2, 4, 5], dry=True)
    assert results[0]["identity"]["instrument_key"] == "GLOBAL_INDEX|^HSI"   # Tokyo closed on Sports Day
    assert results[1]["identity"]["instrument_key"] == "MCX_FO|OCT"
    assert results[2]["identity"]["instrument_key"] == "NCD_FO|1284"         # monthly, not the weekly 1084
    assert counter(tmp_path) is None                                          # plan makes no request


def test_validation_reserves_before_requesting_and_never_exceeds_seven(tmp_path):
    now = ist(2026, 10, 12, 10)
    _, v, transport = validator_for(tmp_path, lambda: now,
                                    (200, quote_payload(GIFT.key, 25100.0, ms(now - timedelta(minutes=2)),
                                                        net_change=40.0)),
                                    (500, b""))
    first = v.run([3])[-1]
    assert first["outcome"] == "VALIDATED" and counter(tmp_path)["used"] == 1
    assert first["analysis"]["last_trade_age_seconds"] == 120.0
    assert v.run([3])[-1]["outcome"] == "NOT RUN: step already validated"
    failed = v.run([4])[-1]
    assert failed["outcome"] == "FAILED (not retried)" and counter(tmp_path)["used"] == 2
    state = counter(tmp_path)
    state["used"] = 7
    (tmp_path / "_budget" / "live_validation.json").write_text(json.dumps(state))
    assert "lifetime cap" in v.run([6])[-1]["outcome"]
    assert len(transport.calls) == 2


def test_owner_extra_request_is_single_use_and_step_specific(tmp_path):
    now = ist(2026, 10, 12, 20)
    _, v, transport = validator_for(tmp_path, lambda: now,
                                    (200, quote_payload(GSPC.key, 6500.0, ms(now - timedelta(seconds=30)))))
    (tmp_path / "_budget").mkdir(exist_ok=True)
    (tmp_path / "_budget" / "live_validation.json").write_text(json.dumps({"used": 7, "succeeded_steps": []}))
    assert "lifetime cap" in v.run([6])[-1]["outcome"]               # other steps stay capped
    assert v.run([1])[-1]["outcome"] == "VALIDATED"                   # the one approved extra
    assert counter(tmp_path)["extra_used"] == {"1": 1} and counter(tmp_path)["used"] == 7
    state = counter(tmp_path)
    state["succeeded_steps"] = []                                     # even if it had failed...
    (tmp_path / "_budget" / "live_validation.json").write_text(json.dumps(state))
    assert "lifetime cap" in v.run([1])[-1]["outcome"]                # ...no second extra
    assert len(transport.calls) == 1


def test_masters_refresh_the_oldest_segment_even_after_restarts(tmp_path):
    for segment, hour in (("global", 12), ("MCX", 8), ("NSE", 10)):
        masters.save_master(tmp_path, segment, gzip.compress(b"[]"), ist(2026, 10, 12, hour), [])
    rows = [{"segment": "MCX_FO"}]
    client, transport = fake_client((200, gzip.compress(json.dumps(rows).encode())))
    source = masters.InstrumentMasterSource(client, tmp_path)          # a fresh process
    armed(client)
    source.poll(ist(2026, 10, 12, 23))
    assert transport.calls[0]["url"].endswith("/MCX.json.gz")          # oldest, not 'global'


def test_status_and_budget_writes_survive_a_momentary_windows_lock(tmp_path, monkeypatch):
    """2026-10-13 05:57 and 2026-10-14 07:35: PermissionError from os.replace on
    collector_status.json (read by the dashboard) ended the collector silently."""
    import os as _os
    from intel import fsutil
    real, calls = _os.replace, {"n": 0}

    def flaky(src, dst):
        calls["n"] += 1
        if calls["n"] % 3:
            raise PermissionError("locked by a reader")
        real(src, dst)

    monkeypatch.setattr(fsutil.os, "replace", flaky)
    monkeypatch.setattr(fsutil.time, "sleep", lambda s: None)
    target = tmp_path / "x.json"
    (tmp_path / "x.tmp").write_text("{}", encoding="utf-8")
    fsutil.replace_with_retry(tmp_path / "x.tmp", target)
    assert target.exists()


def test_an_unexpected_cycle_error_is_logged_and_the_loop_continues(tmp_path):
    from datetime import datetime as _dt
    from app.utils.time_utils import IST
    from intel.collector import Collector
    from intel.config import IntelConfig

    class Boom:
        name, network = "calendar", False

        def poll(self, now):
            return []

    config = IntelConfig(enabled=True, data_dir=tmp_path, sources={})
    collector = Collector(config, [], clock=lambda: _dt(2026, 10, 14, 12, 0, tzinfo=IST),
                          sleeper=lambda s: None)
    cycles = {"n": 0}

    def explode():
        cycles["n"] += 1
        raise PermissionError("budget file locked")

    collector.run_once = explode
    assert collector.run(max_cycles=3) == 0
    assert cycles["n"] == 3 and collector.stats["errors"] == 3
    assert "budget file locked" in (tmp_path / "collector_errors.log").read_text(encoding="utf-8")
