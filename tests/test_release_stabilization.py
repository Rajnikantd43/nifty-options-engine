"""Release tool: preflight refuses unsafe states; deploy is byte-verified and reversible.
Runs against a temporary fake live tree only."""
import datetime as dt
import hashlib
import json
import os

import pytest

import scripts.release_stabilization as release

QUIET = dt.datetime(2026, 10, 24, 20, 0, tzinfo=release.IST)       # Saturday evening


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


@pytest.fixture
def tree(tmp_path, monkeypatch):
    live, rel = tmp_path / "live", tmp_path / "release"
    (live / "app").mkdir(parents=True)
    (live / "app" / "a.py").write_text("old a")
    deps = {f"frozen/f{i}.py": f"frozen {i}" for i in range(8)}
    for path, text in deps.items():
        (live / path).parent.mkdir(parents=True, exist_ok=True)
        (live / path).write_text(text)
    vx1 = live / "data" / "research" / "vx1_forward"
    vx1.mkdir(parents=True)
    (vx1 / "manifest.json").write_text(json.dumps({"body": {"dependencies": {p: digest(t) for p, t in deps.items()}}}))
    (live / ".env").write_text("ENABLE_LIVE_TRADING=False\nAI_REQUIRED='True'\nSMTP_PASSWORD=secret\n")
    (rel / "files" / "app").mkdir(parents=True)
    (rel / "files" / "app" / "a.py").write_text("new a")
    (rel / "files" / "app" / "b.py").write_text("new b")
    (rel / "manifest.json").write_text(json.dumps({"version": "rc-test", "files": {
        "app/a.py": {"sha256": digest("new a"), "live_before": digest("old a")},
        "app/b.py": {"sha256": digest("new b"), "live_before": None}}}))
    monkeypatch.setattr(release, "LIVE", live)
    monkeypatch.setattr(release, "CHECKPOINTS", tmp_path / "checkpoints")
    monkeypatch.setattr(release.dt, "datetime", type("D", (dt.datetime,), {"now": staticmethod(lambda tz=None: QUIET)}))
    return live, rel


def test_preflight_passes_on_a_quiet_safe_tree_and_never_prints_secrets(tree):
    live, rel = tree
    report = release.preflight(rel, now=QUIET)
    assert report["ok"], report
    assert "SMTP_PASSWORD" not in json.dumps(report)


@pytest.mark.parametrize("hazard", ["market_hours", "engine_running", "open_position", "outbox_pending",
                                    "live_trading", "ai_not_required", "drift", "frozen_changed"])
def test_preflight_refuses_each_hazard(tree, hazard):
    live, rel = tree
    now = QUIET
    data = live / "data"
    if hazard == "market_hours":
        now = dt.datetime(2026, 10, 23, 10, 0, tzinfo=release.IST)
    elif hazard == "engine_running":
        (data / "RUNNING.pid").write_text(f"{os.getpid()} x")
    elif hazard == "open_position":
        day = data / QUIET.date().isoformat()
        day.mkdir(parents=True)
        (day / "position_state.csv").write_text(
            'position_id,state_json\nP1,"{""position"": {""is_open"": true}}"\n')
    elif hazard == "outbox_pending":
        (data / "alert_outbox").mkdir(parents=True)
        (data / "alert_outbox" / "x.json").write_text(json.dumps({"state": "HELD"}))
    elif hazard == "live_trading":
        (live / ".env").write_text("ENABLE_LIVE_TRADING=True\nAI_REQUIRED=True\n")
    elif hazard == "ai_not_required":
        (live / ".env").write_text("ENABLE_LIVE_TRADING=False\nAI_REQUIRED=False\n")
    elif hazard == "drift":
        (live / "app" / "a.py").write_text("someone edited a")
    elif hazard == "frozen_changed":
        (live / "frozen" / "f3.py").write_text("tampered")
    assert not release.preflight(rel, now=now)["ok"]


def test_deploy_needs_confirm_then_is_verified_and_reversible(tree):
    live, rel = tree
    assert not release.deploy(rel, confirm=False)["deployed"]
    assert (live / "app" / "a.py").read_text() == "old a"
    record = release.deploy(rel, confirm=True)
    assert record["deployed"], record
    assert release.verify(rel)["all_release"]
    assert (live / "app" / "b.py").read_text() == "new b"
    back = release.rollback(record["checkpoint"], confirm=True)
    assert back["rolled_back"], back
    assert (live / "app" / "a.py").read_text() == "old a" and not (live / "app" / "b.py").exists()
    states = release.verify(rel)["states"]
    assert states["app/a.py"] == "PRE_RELEASE"


def test_live_folder_can_be_named_explicitly(tree, monkeypatch, capsys):
    live, rel = tree
    monkeypatch.setattr(release, "LIVE", live.parent / "elsewhere")
    assert release.main(["verify", "--release", str(rel), "--live", str(live)]) == 1   # pre-release state
    assert '"app/a.py": "PRE_RELEASE"' in capsys.readouterr().out
