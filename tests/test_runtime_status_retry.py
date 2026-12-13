"""write_status survives a momentary Windows file lock but still fails closed."""

import json
import os

import pytest

from app.utils import runtime_status


def test_transient_lock_is_retried(tmp_path, monkeypatch):
    target = tmp_path / "runtime_status.json"
    real_replace, calls = os.replace, {"n": 0}

    def flaky(src, dst):
        calls["n"] += 1
        if calls["n"] <= 2:                         # e.g. OneDrive/dashboard holding the file
            raise PermissionError(5, "Access is denied")
        return real_replace(src, dst)

    monkeypatch.setattr(runtime_status.os, "replace", flaky)
    slept = []
    runtime_status.write_status(target, {"ok": True}, sleep=slept.append)
    assert json.loads(target.read_text()) == {"ok": True}
    assert calls["n"] == 3 and slept == [0.05, 0.1]


def test_persistent_lock_still_raises(tmp_path, monkeypatch):
    def locked(src, dst):
        raise PermissionError(5, "Access is denied")

    monkeypatch.setattr(runtime_status.os, "replace", locked)
    slept = []
    with pytest.raises(PermissionError):
        runtime_status.write_status(tmp_path / "s.json", {"ok": True}, sleep=slept.append)
    assert sum(slept) < 2                            # bounded: never stalls the trading loop


def test_other_errors_are_not_swallowed(tmp_path, monkeypatch):
    def broken(src, dst):
        raise FileNotFoundError("gone")

    monkeypatch.setattr(runtime_status.os, "replace", broken)
    with pytest.raises(FileNotFoundError):
        runtime_status.write_status(tmp_path / "s.json", {"ok": True}, sleep=lambda s: None)
