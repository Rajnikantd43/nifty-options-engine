"""Regression tests for the 2026-10-09 "data directory is not writable" outage.

One transient PermissionError at 12:35 (a OneDrive sync lock on signals.csv)
tripped three failure flags that never reset, and every analysis cycle for the
rest of the session was blocked. These tests pin the fixed behaviour: brief
locks are retried, and health recovers as soon as a write succeeds.
"""

import builtins
from datetime import date

import pytest

from app.config.settings import Settings, StorageConfig
from app.storage import csv_store
from app.storage.csv_store import CsvStore, FILES, RETRY_DELAYS_SECONDS
from app.storage.journal import Journal

from tests.conftest import ist


@pytest.fixture(autouse=True)
def _no_real_sleep(monkeypatch):
    """Retries must never make the suite wait on real time."""
    monkeypatch.setattr(csv_store, "_sleep", lambda seconds: None)


def store_for(tmp_path) -> CsvStore:
    settings = Settings(storage=StorageConfig(data_dir=str(tmp_path / "data")))
    store = CsvStore(settings, date(2026, 10, 9))
    assert store.ensure_ready()
    return store


def event_row(detail: str = "") -> tuple[str, ...]:
    return (ist(12, 35).isoformat(), "INFO", "test", "event", detail)


class FlakyOpen:
    """Fails opening one target file `failures` times, then behaves normally."""

    def __init__(self, target: str, failures: int, mode_contains: str = "a"):
        self.target = target
        self.remaining = failures
        self.mode_contains = mode_contains
        self.real_open = builtins.open
        self.attempts = 0

    def __call__(self, path, mode="r", *args, **kwargs):
        if str(path).endswith(self.target) and self.mode_contains in mode:
            self.attempts += 1
            if self.remaining > 0:
                self.remaining -= 1
                raise PermissionError(13, "The process cannot access the file")
        return self.real_open(path, mode, *args, **kwargs)


# --------------------------------------------------------------- retrying

def test_a_brief_lock_is_retried_and_the_write_succeeds(tmp_path, monkeypatch):
    store = store_for(tmp_path)
    flaky = FlakyOpen("system_events.csv", failures=2)
    monkeypatch.setattr(builtins, "open", flaky)

    assert store.append_one("system_events.csv", event_row()) is True
    assert flaky.attempts == 3
    assert store.write_failures == 0
    assert store.recently_healthy is True


def test_a_retried_write_appends_its_rows_exactly_once(tmp_path, monkeypatch):
    store = store_for(tmp_path)
    monkeypatch.setattr(builtins, "open", FlakyOpen("system_events.csv", failures=2))
    store.append_one("system_events.csv", event_row("once"))
    monkeypatch.undo()
    rows = store.read("system_events.csv")
    assert [row["detail"] for row in rows] == ["once"]


def test_a_persistent_lock_fails_after_every_retry(tmp_path, monkeypatch):
    store = store_for(tmp_path)
    flaky = FlakyOpen("system_events.csv", failures=99)
    monkeypatch.setattr(builtins, "open", flaky)

    assert store.append_one("system_events.csv", event_row()) is False
    assert flaky.attempts == len(RETRY_DELAYS_SECONDS) + 1
    assert store.consecutive_failures == 1
    assert store.recently_healthy is False


# --------------------------------------------------------------- recovery

def test_health_recovers_after_a_failure_once_a_write_succeeds(tmp_path, monkeypatch):
    """The exact outage: one failure must not block the rest of the day."""
    store = store_for(tmp_path)
    monkeypatch.setattr(builtins, "open", FlakyOpen("signals.csv", failures=99))
    store.append_one("signals.csv", tuple("x" for _ in FILES["signals.csv"]))
    assert store.recently_healthy is False

    monkeypatch.undo()
    assert store.append_one("signals.csv", tuple("y" for _ in FILES["signals.csv"])) is True
    assert store.recently_healthy is True
    assert store.consecutive_failures == 0
    assert store.write_failures == 1         # lifetime count is kept for diagnostics


def test_a_transient_header_read_error_does_not_reject_the_file_forever(tmp_path, monkeypatch):
    """Previously _verify_header added the file to _rejected on any OSError."""
    store = store_for(tmp_path)
    monkeypatch.setattr(builtins, "open", FlakyOpen("signals.csv", failures=99, mode_contains="r"))
    assert store.append_one("signals.csv", tuple("x" for _ in FILES["signals.csv"])) is False

    monkeypatch.undo()
    assert store.append_one("signals.csv", tuple("y" for _ in FILES["signals.csv"])) is True
    assert len(store.read("signals.csv")) == 1


def test_a_genuine_schema_mismatch_is_still_rejected_permanently(tmp_path):
    store = store_for(tmp_path)
    with open(store.path("alerts.csv"), "w", newline="", encoding="utf-8") as handle:
        handle.write("completely,different,columns\n")
    row = tuple("x" for _ in FILES["alerts.csv"])
    assert store.append_one("alerts.csv", row) is False
    assert store.append_one("alerts.csv", row) is False
    assert "alerts.csv" in store._rejected


def test_the_write_probe_is_retried(tmp_path, monkeypatch):
    store = store_for(tmp_path)
    monkeypatch.setattr(builtins, "open", FlakyOpen(".write-probe", failures=2, mode_contains="w"))
    assert store.writable() is True


def test_journal_health_recovers_on_the_next_good_cycle(tmp_path, monkeypatch):
    settings = Settings(storage=StorageConfig(data_dir=str(tmp_path / "data")))
    journal = Journal(settings, day=date(2026, 10, 9))
    journal.prepare()

    monkeypatch.setattr(builtins, "open", FlakyOpen("system_events.csv", failures=99))
    journal.healthy = journal.store.append_one("system_events.csv", event_row())
    assert journal.healthy is False

    monkeypatch.undo()
    from app.market_data.models import Candle
    candle = Candle("NSE_INDEX|Nifty 50", ist(12, 40), 5, 1, 2, 0.5, 1.5, closed=True)
    assert journal.write_candles([candle], 5) is True
    assert journal.healthy is True
