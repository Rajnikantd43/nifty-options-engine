"""The offline research tools: option maths and the evaluator's statistics."""

import math

import pytest

from research.backtest import bs_price, greeks
from research.evaluate import bootstrap, summary


def test_implied_volatility_round_trips_through_the_price():
    for call in (True, False):
        price = bs_price(call, 24_900, 25_000, 5 / 365, 0.14)
        iv, delta, gamma, theta, vega = greeks(call, price, 24_900, 25_000, 5 / 365)
        assert iv == pytest.approx(14.0, abs=0.05)
        assert (0 < delta < 1) if call else (-1 < delta < 0)
        assert gamma > 0 and theta < 0 and vega > 0


def test_atm_delta_is_near_one_half():
    price = bs_price(True, 25_000, 25_000, 3 / 365, 0.13)
    assert greeks(True, price, 25_000, 25_000, 3 / 365)[1] == pytest.approx(0.5, abs=0.05)


@pytest.mark.parametrize("price", [None, 0.0, 99.0])
def test_unpriceable_options_give_no_greeks_rather_than_invented_ones(price):
    """At or below intrinsic (spot 25,100, strike 25,000 call) there is no IV."""
    assert greeks(True, price, 25_100, 25_000, 2 / 365) == (None,) * 5


def test_summary_reports_r_multiples_and_drawdown():
    rows = [dict(day="2025-01-01", net=2000.0, R=1.0),
            dict(day="2025-01-02", net=-2000.0, R=-1.0),
            dict(day="2025-01-03", net=-2000.0, R=-1.0)]
    result = summary(rows)
    assert result["n"] == 3 and result["net"] == -2000.0
    assert result["dd"] == -4000.0
    assert result["pf"] == pytest.approx(0.5)


def test_post_close_bars_are_outside_the_regular_session():
    from research.download_history import in_session
    assert in_session("2022-03-25T09:15:00+05:30")
    assert in_session("2022-03-25T15:25:00+05:30")
    assert not in_session("2022-03-25T15:30:00+05:30")
    assert not in_session("2022-03-25T09:10:00+05:30")


def test_index_profile_bounds_dates_and_reports_missing_session_slots(tmp_path):
    from research.data_profile import profile_index

    folder = tmp_path / "index"
    folder.mkdir()
    (folder / "NIFTY_5m_2026-10.csv").write_text(
        "timestamp,open,high,low,close\n"
        "2026-10-15T09:15:00+05:30,100,102,99,101\n"
        "2026-10-15T09:20:00+05:30,101,103,100,102\n"
        "2026-10-15T15:30:00+05:30,102,104,101,103\n"
        "2026-10-16T09:15:00+05:30,200,202,199,201\n",
        encoding="utf-8",
    )

    days, profile = profile_index("NIFTY", "2026-10-15", "2026-10-15", tmp_path)

    assert list(days) == ["2026-10-15"]
    assert profile["rows_used"] == 2
    assert profile["out_of_session_rows"] == 1
    assert profile["session_count"] == 1
    assert profile["missing_slot_count"] == 73
    assert profile["status"] == "WARN"
    assert len(profile["bounded_rows_sha256"]) == 64


def test_index_profile_blocks_invalid_and_duplicate_rows(tmp_path):
    from research.data_profile import profile_index

    folder = tmp_path / "index"
    folder.mkdir()
    (folder / "NIFTY_5m_2026-10.csv").write_text(
        "timestamp,open,high,low,close\n"
        "2026-10-15T09:15:00+05:30,100,102,99,101\n"
        "2026-10-15T09:15:00+05:30,100,102,99,101\n"
        "2026-10-15T09:20:00+05:30,101,100,99,102\n",
        encoding="utf-8",
    )

    _, profile = profile_index("NIFTY", "2026-10-15", "2026-10-15", tmp_path)

    assert profile["duplicate_timestamps"] == 1
    assert profile["invalid_rows"] == 1
    assert profile["status"] == "BLOCKED"


def test_oos_is_refused_without_a_recorded_in_sample_pass(tmp_path, monkeypatch):
    from research import manifest
    monkeypatch.setattr(manifest, "ASSESSMENTS", tmp_path)
    assert not manifest.oos_allowed("stage", "S3", "fp3")
    manifest.record_assessment("stage", {"S1": False, "S3": True}, {"S1": "fp1", "S3": "fp3"}, "run")
    assert manifest.oos_allowed("stage", "S3", "fp3")
    assert not manifest.oos_allowed("stage", "S1", "fp1")
    assert not manifest.oos_allowed("other_stage", "S3", "fp3")


def test_a_pass_does_not_survive_any_change_to_the_tested_configuration(tmp_path, monkeypatch):
    """Codex 2026-10-09: a PASS must be bound to code, data, settings, window and rule."""
    from research import manifest
    monkeypatch.setattr(manifest, "ASSESSMENTS", tmp_path)
    monkeypatch.setattr(manifest, "data_hash", lambda: "data-v1")
    base = dict(stage="stage", strategy="S3", window=["2024-10-01", "2026-01-31"],
                rule="rule-v1", extra={"cost": 4.0})
    passed = manifest.fingerprint(**base)
    manifest.record_assessment("stage", {"S3": True}, {"S3": passed}, "run")
    assert manifest.oos_allowed("stage", "S3", manifest.fingerprint(**base))

    for change in ({"window": ["2024-10-01", "2026-03-31"]}, {"rule": "rule-v2"},
                   {"extra": {"cost": 3.0}}):
        assert not manifest.oos_allowed("stage", "S3", manifest.fingerprint(**{**base, **change}))
    monkeypatch.setattr(manifest, "data_hash", lambda: "data-v2")
    assert not manifest.oos_allowed("stage", "S3", manifest.fingerprint(**base))
    monkeypatch.setattr(manifest, "data_hash", lambda: "data-v1")
    monkeypatch.setattr(manifest, "source_hashes", lambda: {"research/screen.py": "edited"})
    assert not manifest.oos_allowed("stage", "S3", manifest.fingerprint(**base))


def test_weekly_block_bootstrap_resamples_whole_weeks_reproducibly():
    from datetime import date, timedelta
    from research.evaluate import block_bootstrap
    start = date(2025, 1, 6)                       # a Monday
    trades = [dict(day=(start + timedelta(weeks=w, days=d)).isoformat(), R=(1.0 if w % 2 else -0.5))
              for w in range(40) for d in (0, 2)]
    first = block_bootstrap(trades)
    assert first == block_bootstrap(trades)        # fixed seed: identical every run
    mean, low, high, weeks, n, status = first
    assert (weeks, n, status) == (40, 80, "OK")
    assert low < mean < high
    few = block_bootstrap(trades[:20])             # 10 weeks < 30
    assert few[5] == "INCONCLUSIVE" and math.isnan(few[1])


def test_each_run_gets_its_own_manifest(tmp_path, monkeypatch):
    from research import manifest
    monkeypatch.setattr(manifest, "MANIFESTS", tmp_path)
    monkeypatch.setattr(manifest, "data_hash", lambda: "data")
    first = manifest.write_manifest("run")
    second = manifest.write_manifest("run")
    assert first != second and len(list(tmp_path.glob("*.json"))) == 2


def test_an_old_option_print_is_not_an_executable_price(monkeypatch):
    from research import option_sim
    rows = [("2025-01-02T09:30:00+05:30", 100.0), ("2025-01-02T10:30:00+05:30", 90.0)]
    monkeypatch.setattr(option_sim, "series", lambda *a: rows)
    assert option_sim.price_at("E", "CE", 1, "2025-01-02", "10:40") == 90.0     # 10 min old
    assert option_sim.price_at("E", "CE", 1, "2025-01-02", "10:45") is None     # 15 min old
    assert option_sim.price_at("E", "CE", 1, "2025-01-02", "09:20") is None     # nothing yet
    assert option_sim.price_at("E", "CE", 1, "2025-01-03", "09:20") is None     # other session


def test_bootstrap_interval_contains_the_mean_and_refuses_tiny_samples():
    values = [0.5, -0.2, 0.1, 0.3, -0.4, 0.2, 0.0, 0.6]
    low, high = bootstrap(values)
    assert low < sum(values) / len(values) < high
    assert all(math.isnan(x) for x in bootstrap([1.0, 2.0]))


def test_research_constant_override_reaches_the_engine_only_when_set(monkeypatch):
    from app.analysis import signal_engine
    from app.config.settings import load_settings
    from research import backtest
    original = signal_engine._MIN_ROOM_ATR
    try:
        monkeypatch.delenv("NIFTY_RESEARCH_MIN_ROOM_ATR", raising=False)
        backtest._apply_research_overrides()
        assert signal_engine._MIN_ROOM_ATR == original
        monkeypatch.setenv("NIFTY_RESEARCH_MIN_ROOM_ATR", "0.0")
        backtest._apply_research_overrides()
        assert signal_engine._MIN_ROOM_ATR == 0.0
        # Not a Settings field, so _settings must skip it rather than reject it.
        backtest._settings(load_settings(), {"min_room_atr": "0"})
    finally:
        signal_engine._MIN_ROOM_ATR = original


def test_room_filter_off_disables_the_room_check_in_workers_only(monkeypatch):
    from app.analysis import signal_engine
    from research import backtest
    original = signal_engine._room_check
    try:
        monkeypatch.setenv("NIFTY_RESEARCH_ROOM_FILTER", "off")
        backtest._apply_research_overrides()
        assert signal_engine._room_check(None, 0.0, 10.0, None) is None
    finally:
        signal_engine._room_check = original
    import pytest as _pytest
    with _pytest.raises(SystemExit):
        backtest._research_value("room_filter", "on")
