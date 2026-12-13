"""CM10: scheduled history refreshes can never replace protected history files.

Temporary directories and a fake client only: no provider call, no real archive."""

import json
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.utils import evidence_guard as eg
from research import download_history as dh


def bars(day, n=75, offset=0.0):
    t = datetime.fromisoformat(f"{day}T09:15:00+05:30")
    return [[(t + timedelta(minutes=5 * i)).isoformat(), 1.0, 2.0, 0.5, 23000.0 + i + offset, 0, 0] for i in range(n)]


def fake_pacer(rows):
    client = SimpleNamespace(historical_candles=lambda *a: rows["value"])
    return SimpleNamespace(client=client, calls=0)


@pytest.fixture
def history(tmp_path, monkeypatch):
    monkeypatch.setattr(dh, "HISTORY_DIR", tmp_path)
    monkeypatch.setattr(dh.time, "sleep", lambda s: None)
    return tmp_path


def test_scheduled_refresh_stages_and_never_replaces_the_month_file(history):
    rows = {"value": bars("2026-10-20")}
    pacer = fake_pacer(rows)
    dh.download_index(pacer, dh.NIFTY, "NIFTY", date(2026, 10, 1), date(2026, 10, 21))
    month = history / "index" / "NIFTY_5m_2026-10.csv"
    created = month.read_bytes()                               # new month: created once
    rows["value"] = bars("2026-10-20", offset=5.0) + bars("2026-10-21")   # provider REVISES 20 Oct
    dh.download_index(pacer, dh.NIFTY, "NIFTY", date(2026, 10, 1), date(2026, 10, 21))
    assert month.read_bytes() == created                       # protected bytes unchanged
    staged = dh.staged_index_files("NIFTY", "2026-10", history)
    assert len(staged) >= 1 and "23005.0" in staged[0].read_text()
    assert not list((history / "index").glob("*.part"))


def test_owner_publication_is_append_only_and_versions_the_old_bytes(history):
    month = history / "index" / "NIFTY_5m_2026-10.csv"
    pacer = fake_pacer({"value": bars("2026-10-20")})
    dh.download_index(pacer, dh.NIFTY, "NIFTY", date(2026, 10, 1), date(2026, 10, 21))
    old = month.read_bytes()
    pacer = fake_pacer({"value": bars("2026-10-20") + bars("2026-10-21")})
    dh.download_index(pacer, dh.NIFTY, "NIFTY", date(2026, 10, 1), date(2026, 10, 21), publish=True)
    assert month.read_bytes().startswith(old) and len(month.read_text().splitlines()) == 151
    (version,) = (history / "versions" / "index").glob("*.csv")
    assert version.read_bytes() == old
    pacer = fake_pacer({"value": bars("2026-10-20", offset=1.0) + bars("2026-10-21")})
    before = month.read_bytes()
    dh.download_index(pacer, dh.NIFTY, "NIFTY", date(2026, 10, 1), date(2026, 10, 21), publish=True)
    assert month.read_bytes() == before                        # a revision is refused
    results = [json.loads(x)["result"] for x in (history / "publications.jsonl").read_text().splitlines()]
    assert results == ["PUBLISHED", "REFUSED_REVISION"]


def test_completed_months_are_never_requested_or_touched(history):
    path = history / "index" / "NIFTY_5m_2026-09.csv"
    path.parent.mkdir(parents=True)
    path.write_text("timestamp,open,high,low,close\n", encoding="utf-8")
    asked = []
    pacer = SimpleNamespace(client=SimpleNamespace(historical_candles=lambda *a: asked.append(a) or []), calls=0)
    dh.download_index(pacer, dh.NIFTY, "NIFTY", date(2026, 9, 1), date(2026, 9, 30) + timedelta(days=5))
    assert len(asked) == 1 and path.read_text() == "timestamp,open,high,low,close\n"   # only October asked


def test_write_rows_refuses_to_replace_different_bytes(tmp_path):
    path = tmp_path / "CE_23000.csv"
    dh.write_rows(path, ("a",), [(1,)])
    dh.write_rows(path, ("a",), [(1,)])                        # identical: no-op
    with pytest.raises(eg.EvidenceCollision):
        dh.write_rows(path, ("a",), [(2,)])
    assert path.read_text().splitlines() == ["a", "1"]


def test_write_once_survives_interruption_without_a_torn_file(tmp_path, monkeypatch):
    path = tmp_path / "x.json"

    def crash(*a):
        raise OSError("power loss")
    monkeypatch.setattr(eg.os, "link", crash)
    monkeypatch.setattr(eg.os, "rename", crash)
    with pytest.raises(OSError):
        eg.write_once(path, b"complete")
    assert not path.exists() and not list(tmp_path.iterdir())   # no partial final file, temp removed
    monkeypatch.undo()
    assert eg.write_once(path, b"complete") and path.read_bytes() == b"complete"


def test_expiry_list_may_only_grow(history, monkeypatch):
    root = history / "options"
    root.mkdir()
    (root / "expiries.json").write_text(json.dumps(["2026-10-06", "2026-10-13"]), encoding="utf-8")
    pacer = SimpleNamespace(get=lambda *a, **k: {"data": ["2026-10-13"]})
    monkeypatch.setattr(dh, "load_index", lambda name: {})
    with pytest.raises(eg.EvidenceCollision):
        dh.download_options(pacer)
    assert json.loads((root / "expiries.json").read_text()) == ["2026-10-06", "2026-10-13"]


def test_is_append_only():
    old = [("2026-10-20T15:25", "1")]
    assert eg.is_append_only(old, old + [("2026-10-21T09:15", "2")])
    assert not eg.is_append_only(old, [("2026-10-20T15:25", "9")])
    assert not eg.is_append_only(old, old + [("2026-10-19T09:15", "2")])
