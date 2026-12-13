"""Atomic JSON survives a momentary Windows file lock; ledger bookkeeping never raises."""

import json

import pytest

from app.utils import durable_artifacts as da


def test_a_brief_replace_lock_is_retried(tmp_path, monkeypatch):
    real, calls = da.os.replace, {"n": 0}

    def flaky(src, dst):
        calls["n"] += 1
        if calls["n"] < 3:
            raise PermissionError("locked by sync")
        real(src, dst)

    monkeypatch.setattr(da.os, "replace", flaky)
    da.atomic_json(tmp_path / "x.json", {"a": 1}, sleep=lambda s: None)
    assert json.loads((tmp_path / "x.json").read_text(encoding="utf-8")) == {"a": 1}
    assert not list(tmp_path.glob("*.tmp"))


def test_a_persistent_lock_still_raises_and_leaves_no_temp_file(tmp_path, monkeypatch):
    def locked(src, dst):
        raise PermissionError("locked")

    monkeypatch.setattr(da.os, "replace", locked)
    with pytest.raises(PermissionError):
        da.atomic_json(tmp_path / "x.json", {"a": 1}, sleep=lambda s: None)
    assert not list(tmp_path.glob("*.tmp"))


def test_ledger_record_reports_failure_instead_of_raising(tmp_path, monkeypatch):
    ledger = da.ShadowLedger(tmp_path, "run1")
    assert ledger.record("c1", "PENDING") is True
    monkeypatch.setattr(da, "atomic_json", lambda *a, **k: (_ for _ in ()).throw(PermissionError("x")))
    assert ledger.record("c1", "FAILED", error="X") is False
    assert json.loads((tmp_path / "run1" / "c1.json").read_text(encoding="utf-8"))["state"] == "PENDING"
