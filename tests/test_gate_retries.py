"""rc-.44 (owner, 18 Nov 2026): pre-open gate retries every 15 minutes until 10:20 and immediate
FAIL / did-not-run / recovery alerts from the early-alerts watcher.

17 and 18 Nov: the 08:50 and 09:20 gate runs FAILED on funds; funds were added later but no run was
left, and nobody was told until a real entry was skipped (18 Nov 09:40). These tests pin:
* retries never replace a valid PASS (sequential runs, overlapping runs, a PASS that appears while a
  run is checking), a later retry can turn FAIL into PASS, and a busy run writes nothing;
* the task schedule matches the watcher's schedule, cannot overlap itself, and stays read-only;
* the alert fires once per failure set, names the fix and the next retry, says when no retry is
  left, reports a PASS the engine rejects, and reports recovery only after an alert was sent.
"""
import json
import re
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from app.live import preopen
from app.reports import early_alerts as ea
from app.utils.time_utils import IST
from scripts import preopen_gate as gate
from tests.test_preopen_gate import FakeMarket, FakeOrderClient, _main_env, _morning

ROOT = Path(__file__).resolve().parents[1]


def _artifact(tmp_path):
    return next((tmp_path / "data").rglob("preopen_gate.json"))


def _status(tmp_path):
    return json.loads(_artifact(tmp_path).read_text(encoding="utf-8"))["payload"]["status"]


def _funds(monkeypatch, amount):
    import app.live.orders as orders_module
    monkeypatch.setattr(orders_module, "UpstoxOrderClient", lambda s: FakeOrderClient(funds=amount))


# ------------------------------------------------------------------ gate script: retries

def test_funds_fail_then_a_later_retry_passes(tmp_path, monkeypatch):
    """The 18 Nov case: 08:50 FAIL on funds; funds added; the next 15-minute retry issues a PASS."""
    _main_env(tmp_path, monkeypatch, FakeMarket())
    _funds(monkeypatch, 1_000.0)
    assert gate.main() == 1 and _status(tmp_path) == "FAIL"
    _main_env(tmp_path, monkeypatch, FakeMarket(), clock=_morning() + timedelta(minutes=15))
    _funds(monkeypatch, 50_000.0)
    assert gate.main() == 0 and _status(tmp_path) == "PASS"


def test_every_retry_after_a_pass_leaves_it_byte_identical(tmp_path, monkeypatch):
    """PASS at 08:50; the account then fails every check (manual position, no funds, token
    expired); all six later retries keep the PASS untouched and write nothing."""
    _main_env(tmp_path, monkeypatch, FakeMarket())
    assert gate.main() == 0
    before = _artifact(tmp_path).read_bytes()
    for step in range(1, 7):
        _main_env(tmp_path, monkeypatch, FakeMarket(fail_auth=True, held=[("NSE_FO|1", 65)]),
                  clock=_morning() + timedelta(minutes=15 * step))
        _funds(monkeypatch, 0.0)
        assert gate.main() == 0
        assert _artifact(tmp_path).read_bytes() == before


def test_a_pass_that_appears_during_a_run_is_never_replaced(tmp_path, monkeypatch):
    """A run outside the lock (e.g. an older gate version) writes a PASS while this run is
    checking an account that now fails: the pre-write re-check keeps the PASS."""
    settings, root = _main_env(tmp_path, monkeypatch, FakeMarket(held=[("NSE_FO|1", 65)]))
    original = gate.run_checks

    def checks_then_pass_appears(s, **k):
        out = original(s, **k)
        other = dict(k, market=FakeMarket())
        payload = gate.build_payload(s, original(s, **other), k["now"], k["root"], k["data_dir"])
        assert payload["status"] == "PASS"
        preopen.write_artifact(preopen.artifact_path(k["data_dir"], payload["day"]), payload,
                               preopen.load_or_create_key(preopen.default_key_path()))
        return out
    monkeypatch.setattr(gate, "run_checks", checks_then_pass_appears)
    assert gate.main() == 0
    assert _status(tmp_path) == "PASS"


def test_a_busy_lock_writes_nothing(tmp_path, monkeypatch, capsys):
    """An overlapping run (manual run during a task run) exits 2 and writes no artifact."""
    settings, _ = _main_env(tmp_path, monkeypatch, FakeMarket())
    held = gate.RunLock(settings.storage.data_path() / _morning().date().isoformat() / ".preopen_gate.lock")
    assert held.acquire()
    try:
        # a second handle in the same process: Windows byte-range locks are per handle
        assert gate.main() == gate.BUSY
        assert "another gate run is in progress" in capsys.readouterr().out
        assert not list((tmp_path / "data").rglob("preopen_gate.json"))
    finally:
        held.release()
    assert gate.main() == 0 and _status(tmp_path) == "PASS"           # lock released: runs normally


def test_the_lock_is_released_after_a_crash_inside_the_run(tmp_path, monkeypatch):
    _main_env(tmp_path, monkeypatch, FakeMarket())

    def boom(*a, **k):
        raise RuntimeError("crash inside the run")
    real = gate._run
    monkeypatch.setattr(gate, "_run", boom)
    with pytest.raises(RuntimeError):
        gate.main()
    monkeypatch.setattr(gate, "_run", real)
    assert gate.main() == 0 and _status(tmp_path) == "PASS"


def test_an_unlockable_lock_file_fails_closed(tmp_path, monkeypatch):
    _main_env(tmp_path, monkeypatch, FakeMarket())
    monkeypatch.setattr(gate.RunLock, "acquire", lambda self: (_ for _ in ()).throw(PermissionError("denied")))
    assert gate.main() == gate.BUSY
    assert not list((tmp_path / "data").rglob("preopen_gate.json"))


def test_the_gate_script_still_has_no_order_or_live_stop_writes():
    source = (ROOT / "scripts" / "preopen_gate.py").read_text(encoding="utf-8")
    for forbidden in ("place_order", "cancel_order", "modify_order", "LIVE_STOP\").unlink",
                      "LIVE_STOP\").write", "LIVE_STOP\").touch"):
        assert forbidden not in source


SENTINEL = "Bearer SENTINEL-abc123"


@pytest.mark.parametrize("message,expected", [
    (f"HTTP 401 Unauthorized: {SENTINEL}", "BrokerError (HTTP 401)"),
    (f"UDAPI100050 Invalid token {SENTINEL}", "BrokerError (UDAPI100050)"),
    (f"status 503 UDAPI100500 body={SENTINEL}", "BrokerError (HTTP 503; UDAPI100500)"),
    (f"no code here {SENTINEL}", "BrokerError"),
    ("timeout after 10.500 s", "BrokerError"),                       # decimals are not statuses
    ("order 123 qty 650 price 404", "BrokerError"),                  # unlabelled numbers are never copied
    ("UDAPI12 short code", "BrokerError"),
])
def test_safe_error_keeps_codes_and_drops_text(message, expected):
    class BrokerError(Exception):
        pass
    assert gate.safe_error(BrokerError(message)) == expected


def test_broker_error_text_never_reaches_the_artifact_or_the_log(tmp_path, monkeypatch, capsys):
    """Codex 18 Nov (round 3): a sentinel in a broker exception is absent from both outputs."""
    class Leaky(FakeMarket):
        def check(self):
            raise RuntimeError(f"HTTP 401 UDAPI100050 {SENTINEL}")
    _main_env(tmp_path, monkeypatch, Leaky())
    log = tmp_path / "gate.log"
    monkeypatch.setattr(gate, "PROJECT_ROOT", tmp_path)               # logs/preopen_gate.log under tmp
    assert gate.main() == 1
    artifact = _artifact(tmp_path).read_text(encoding="utf-8")
    logged = (tmp_path / "logs" / "preopen_gate.log").read_text(encoding="utf-8")
    out = capsys.readouterr().out
    for text in (artifact, logged, out):
        assert "SENTINEL" not in text
    assert "RuntimeError (HTTP 401; UDAPI100050)" in artifact and "RuntimeError (HTTP 401; UDAPI100050)" in logged


def test_an_unreadable_pass_is_never_overwritten(tmp_path, monkeypatch, capsys):
    """Codex round 4: a sharing violation that outlasts the read retries, then clears before the
    write, must not let a later run replace a valid PASS (the account now fails)."""
    _main_env(tmp_path, monkeypatch, FakeMarket())
    assert gate.main() == 0
    path = _artifact(tmp_path)
    before = path.read_bytes()
    _main_env(tmp_path, monkeypatch, FakeMarket(held=[("NSE_FO|1", 65)]), clock=_morning() + timedelta(minutes=15))
    real = Path.read_bytes

    def locked(self):
        if self.name == "preopen_gate.json":
            raise PermissionError("sharing violation")
        return real(self)
    monkeypatch.setattr(Path, "read_bytes", locked)
    monkeypatch.setattr(gate.time, "sleep", lambda s: None)
    assert gate.main() == gate.INDETERMINATE
    monkeypatch.setattr(Path, "read_bytes", real)
    assert path.read_bytes() == before                                # PASS untouched
    assert "cannot be read; this run writes nothing" in capsys.readouterr().out


def test_a_pass_unreadable_only_at_the_pre_write_check_is_kept(tmp_path, monkeypatch):
    """The first check sees no artifact; another process then writes a PASS that is locked when
    this run re-checks: nothing is written."""
    settings, _ = _main_env(tmp_path, monkeypatch, FakeMarket(held=[("NSE_FO|1", 65)]))
    calls = {"n": 0}
    real_state = gate._artifact_state

    def states(*a, **k):
        calls["n"] += 1
        return "NOT_PASS" if calls["n"] == 1 else "UNKNOWN"
    monkeypatch.setattr(gate, "_artifact_state", states)
    assert gate.main() == gate.INDETERMINATE
    assert not list((tmp_path / "data").rglob("preopen_gate.json"))


def test_an_existing_unreadable_key_is_never_replaced(tmp_path, monkeypatch):
    _main_env(tmp_path, monkeypatch, FakeMarket())
    key = tmp_path / "gate.key"
    key.write_bytes(b"short")                                          # exists but unusable
    assert gate.main() == 1
    assert key.read_bytes() == b"short"                               # not replaced
    assert not list((tmp_path / "data").rglob("preopen_gate.json"))   # nothing written


def test_a_locked_key_is_indeterminate(tmp_path, monkeypatch):
    _main_env(tmp_path, monkeypatch, FakeMarket())
    assert gate.main() == 0                                           # key + PASS exist
    real = Path.read_bytes
    monkeypatch.setattr(Path, "read_bytes", lambda self: (_ for _ in ()).throw(PermissionError("x"))
                        if self.name == "gate.key" else real(self))
    monkeypatch.setattr(gate.time, "sleep", lambda s: None)
    assert gate.artifact_state(gate.load_settings(), _morning(), gate.load_settings().storage.data_path(),
                               gate.PROJECT_ROOT) == "UNKNOWN"


def test_halt_reason_text_never_reaches_the_artifact_or_log(tmp_path, monkeypatch, capsys):
    """Codex round 4: a broker message inside today's halt reason is not copied."""
    settings, _ = _main_env(tmp_path, monkeypatch, FakeMarket())
    day = settings.storage.data_path() / _morning().date().isoformat()
    day.mkdir(parents=True, exist_ok=True)
    (day / "live_state.json").write_text(json.dumps({"halted": f"order book read failed: {SENTINEL}",
                                                     "trades": []}), encoding="utf-8")
    assert gate.main() == 1
    assert "SENTINEL" not in _artifact(tmp_path).read_text(encoding="utf-8")
    assert "SENTINEL" not in capsys.readouterr().out
    assert "halted (reason in live_state.json)" in _artifact(tmp_path).read_text(encoding="utf-8")


def test_queued_gate_emails_are_dropped_only_after_recovery_is_delivered():
    from scripts import early_alerts as watcher
    queued = lambda: [{"alert": {"key": "ops:preopen_gate:fail:funds"}, "attempts": 1, "next_at": 0},
                      {"alert": {"key": "ops:memory_pressure:low"}, "attempts": 1, "next_at": 0}]
    # recovery admitted but its email failed: the FAIL retry is kept
    state = {"sent": {"ops:preopen_gate:fail:funds": "t", "ops:preopen_gate:pass": "t"}, "retry": queued()}
    assert len(watcher.due_retries(state, _at("09:30"))) == 2
    # recovery delivered: the obsolete FAIL retry is dropped
    state = {"sent": {"ops:preopen_gate:pass": "t"}, "delivered": {"ops:preopen_gate:pass": "t"}, "retry": queued()}
    due = watcher.due_retries(state, _at("09:30"))
    assert [r["alert"]["key"] for r in due] == ["ops:memory_pressure:low"]


def test_a_tracked_file_read_error_during_the_final_check_keeps_the_pass(tmp_path, monkeypatch):
    """Codex round 5: a transient PermissionError on a tracked engine file must not turn an existing
    PASS into 'invalid' (file_hashes would report MISSING)."""
    settings, root = _main_env(tmp_path, monkeypatch, FakeMarket())
    for rel in preopen.TRACKED_FILES:
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("# code\n", encoding="utf-8")
    assert gate.main() == 0
    path = _artifact(tmp_path)
    before = path.read_bytes()
    _main_env(tmp_path, monkeypatch, FakeMarket(held=[("NSE_FO|1", 65)]), clock=_morning() + timedelta(minutes=15))
    real = Path.read_bytes
    monkeypatch.setattr(Path, "read_bytes", lambda self: (_ for _ in ()).throw(PermissionError("locked"))
                        if self.name == "executor.py" else real(self))
    monkeypatch.setattr(gate.time, "sleep", lambda s: None)
    assert gate.main() == gate.INDETERMINATE
    monkeypatch.setattr(Path, "read_bytes", real)
    assert path.read_bytes() == before


def test_a_read_error_only_inside_verify_cannot_invalidate_the_pass(tmp_path, monkeypatch):
    """Codex round 6: the surrounding reads succeed and only verify()'s own hashing would fail;
    verify runs on private copies, so the live file is not read inside it at all."""
    settings, root = _main_env(tmp_path, monkeypatch, FakeMarket())
    for rel in preopen.TRACKED_FILES:
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("# code\n", encoding="utf-8")
    assert gate.main() == 0
    before = _artifact(tmp_path).read_bytes()
    real_hashes = preopen.file_hashes

    def hashes(r):
        if Path(r) == root:                                          # a read of the live tree inside verify
            return {rel: "MISSING" for rel in preopen.TRACKED_FILES}
        return real_hashes(r)
    monkeypatch.setattr(preopen, "file_hashes", hashes)
    assert gate.artifact_state(settings, _morning(), settings.storage.data_path(), root) == "PASS"
    _main_env(tmp_path, monkeypatch, FakeMarket(held=[("NSE_FO|1", 65)]), clock=_morning() + timedelta(minutes=15))
    monkeypatch.setattr(preopen, "file_hashes", hashes)
    assert gate.main() == 0 and _artifact(tmp_path).read_bytes() == before


def test_queued_gate_emails_are_rechecked_before_sending():
    from scripts import early_alerts as watcher
    off = {"alert": {"key": "ops:preopen_gate:fail:funds"}}
    rec = {"alert": {"key": "ops:preopen_gate:pass"}}
    other = {"alert": {"key": "ops:memory_pressure:low"}}
    state = {"delivered": {}}
    assert not watcher.gate_retry_stale(state, off, lambda: "FAILED")  # still failing: send
    assert not watcher.gate_retry_stale(state, off, lambda: 1 / 0)     # cannot tell: keep the warning
    assert watcher.gate_retry_stale(state, off, lambda: None)          # valid PASS now: stale
    state["delivered"]["ops:preopen_gate:pass"] = "t"                  # recovery delivered in this batch
    assert watcher.gate_retry_stale(state, off, lambda: "FAILED")
    assert not watcher.gate_retry_stale(state, rec, lambda: None)      # PASS still valid: send
    assert watcher.gate_retry_stale(state, rec, lambda: "FAILED")      # PASS no longer valid: drop
    assert watcher.gate_retry_stale(state, rec, lambda: 1 / 0)         # cannot tell: drop
    assert not watcher.gate_retry_stale(state, other, lambda: 1 / 0)   # other alerts untouched


def test_the_retry_loop_rechecks_each_gate_email():
    source = (ROOT / "scripts" / "early_alerts.py").read_text(encoding="utf-8")
    loop = source[source.index("for r in due_retries"):]
    assert loop.index("gate_retry_stale") < loop.index("notifier.send")


def test_a_malformed_signature_is_repairable_not_unknown(tmp_path, monkeypatch):
    """Codex round 9: a non-ASCII signature makes compare_digest raise TypeError; that is a format
    error (NOT_PASS), so a retry rewrites the artifact."""
    settings, root = _main_env(tmp_path, monkeypatch, FakeMarket())
    assert gate.main() == 0
    path = _artifact(tmp_path)
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["signature"] = "é" * 64
    path.write_text(json.dumps(doc), encoding="utf-8")
    assert gate.artifact_state(settings, _morning(), settings.storage.data_path(), root) == "NOT_PASS"
    assert gate.main() == 0 and json.loads(path.read_text(encoding="utf-8"))["signature"] != "é" * 64


def test_a_dropped_undelivered_recovery_is_rearmed():
    source = (ROOT / "scripts" / "early_alerts.py").read_text(encoding="utf-8")
    loop = source[source.index("for r in due_retries"):]
    assert 'state.get("sent", {}).pop("ops:preopen_gate:pass", None)' in loop


def test_well_formed_bytes_reported_unreadable_are_unknown(tmp_path, monkeypatch):
    settings, root = _main_env(tmp_path, monkeypatch, FakeMarket())
    assert gate.main() == 0
    monkeypatch.setattr(preopen, "verify", lambda *a, **k: "pre-open gate artifact unreadable or malformed")
    assert gate.artifact_state(settings, _morning(), settings.storage.data_path(), root) == "UNKNOWN"


def test_a_delayed_scheduled_run_after_1030_writes_nothing(tmp_path, monkeypatch, capsys):
    _main_env(tmp_path, monkeypatch, FakeMarket(), clock=_morning().replace(hour=10, minute=31))
    assert gate.main(["--scheduled"]) == gate.TOO_LATE
    assert not list((tmp_path / "data").rglob("preopen_gate.json"))
    assert "past the 10:30 cutoff" in capsys.readouterr().out
    _main_env(tmp_path, monkeypatch, FakeMarket(), clock=_morning().replace(hour=10, minute=20))
    assert gate.main(["--scheduled"]) == 0                           # inside the window
    _main_env(tmp_path, monkeypatch, FakeMarket(), clock=_morning().replace(hour=11, minute=0))
    assert gate.main([]) == 0                                        # manual run: owner's decision


@pytest.mark.parametrize("publish_at", [(10, 29, 50), (10, 30, 5)])
def test_cutoff_is_enforced_at_publication_with_a_margin(tmp_path, monkeypatch, publish_at):
    """Codex rounds 7-8: started 10:29:40; publication at 10:29:50 (inside the 15 s replace margin)
    or 10:30:05 writes nothing, and an existing FAIL stays as it is."""
    start = _morning().replace(hour=10, minute=29, second=40)
    _main_env(tmp_path, monkeypatch, FakeMarket(), clock=start)
    later = _morning().replace(hour=publish_at[0], minute=publish_at[1], second=publish_at[2])
    monkeypatch.setattr(gate, "now_ist", iter([start, start] + [later] * 10).__next__)
    assert gate.main(["--scheduled"]) == gate.TOO_LATE
    assert not list((tmp_path / "data").rglob("preopen_gate.json"))


def test_a_scheduled_run_well_before_the_cutoff_publishes(tmp_path, monkeypatch):
    _main_env(tmp_path, monkeypatch, FakeMarket(), clock=_morning().replace(hour=10, minute=29, second=40))
    assert gate.main(["--scheduled"]) == 0 and _status(tmp_path) == "PASS"


def test_an_earlier_recovery_never_drops_a_later_outage_alert():
    """Codex round 8: FAIL, recovery delivered at 09:20, PASS later invalid at 11:00 and that OFF
    email failed: its retry is still sent."""
    from scripts import early_alerts as watcher
    state = {"delivered": {"ops:preopen_gate:pass": _at("09:20").isoformat()}}
    later_off = {"alert": {"key": "ops:preopen_gate:invalid", "at": _at("10:40").isoformat()}}
    earlier_off = {"alert": {"key": "ops:preopen_gate:fail:funds", "at": _at("08:51").isoformat()}}
    assert not watcher.gate_retry_stale(state, later_off, lambda: "FAILED")
    assert watcher.gate_retry_stale(state, earlier_off, lambda: "FAILED")
    assert gate._after_cutoff(_morning().replace(hour=10, minute=30, second=1))
    assert not gate._after_cutoff(_morning().replace(hour=10, minute=30, second=0))


def test_a_copy_read_error_matching_the_recorded_code_is_unknown(tmp_path, monkeypatch):
    """Codex round 7: verify() reports a code change only because re-reading the private copies
    failed; the captured bytes match the artifact, so the result is UNKNOWN, not NOT_PASS."""
    settings, root = _main_env(tmp_path, monkeypatch, FakeMarket())
    for rel in preopen.TRACKED_FILES:
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("# code\n", encoding="utf-8")
    assert gate.main() == 0
    monkeypatch.setattr(preopen, "file_hashes", lambda r: {rel: "MISSING" for rel in preopen.TRACKED_FILES})
    assert gate.artifact_state(settings, _morning(), settings.storage.data_path(), root) == "UNKNOWN"


def test_task_passes_the_scheduled_flag():
    text = (ROOT / "scripts" / "install_preopen_gate_task.ps1").read_text(encoding="utf-8")
    assert "--scheduled" in text and gate.SCHEDULED_CUTOFF == "10:30"


def test_dashboard_lineage_names_the_gate_retries_and_watcher_input():
    source = (ROOT / "scripts" / "agent_dashboard.py").read_text(encoding="utf-8")
    assert "retries every 15 min to 10:20" in source
    assert "preopen_gate.json, emails FAIL / did-not-run / recovery" in source


def test_state_path_does_no_io_and_save_creates_the_folder(tmp_path):
    from scripts import early_alerts as watcher
    path = watcher.state_file(tmp_path / "nope", _at("09:00"))
    assert not (tmp_path / "nope").exists()
    watcher.save_state(path, {"day": "2026-11-18"})
    assert path.exists()


def test_save_state_survives_an_io_error(tmp_path, monkeypatch, capsys):
    from scripts import early_alerts as watcher
    monkeypatch.setattr(Path, "mkdir", lambda self, **k: (_ for _ in ()).throw(OSError("disk")))
    watcher.save_state(tmp_path / "x" / "s.json", {})                  # no exception
    assert "state not saved" in capsys.readouterr().out


# ------------------------------------------------------------------ task schedule

def test_task_schedule_matches_the_watcher_and_cannot_overlap():
    text = (ROOT / "scripts" / "install_preopen_gate_task.ps1").read_text(encoding="utf-8")
    times = tuple(re.search(r"\$times = (.+)", text).group(1).replace("'", "").replace(" ", "").split(","))
    assert times == ea.GATE_RUN_TIMES
    assert times[0] == "08:50" and times[-1] <= "10:30"
    gaps = [(int(b[:2]) * 60 + int(b[3:])) - (int(a[:2]) * 60 + int(a[3:])) for a, b in zip(times, times[1:])]
    assert set(gaps) == {15}
    limit = int(re.search(r"ExecutionTimeLimit \(New-TimeSpan -Minutes (\d+)\)", text).group(1))
    assert limit < 15                                                # a run ends before the next starts
    assert "-MultipleInstances IgnoreNew" in text
    assert "-RunLevel Limited" in text and "Highest" not in text


# ------------------------------------------------------------------ watcher alert

def _at(clock, day=datetime(2026, 11, 18, tzinfo=IST)):
    h, m = map(int, clock.split(":"))
    return day.replace(hour=h, minute=m)


def _write(data, clock, status, failed=(), day="2026-11-18"):
    details = {"funds": "1 lot (65) ATM 25350 exp 2026-11-23 needs ~Rs 12,287: funds DO NOT cover it; "
                        "within allocation Rs 30,000"}
    checks = {name: {"ok": name not in failed, "detail": details.get(name, f"{name} detail")}
              for name in ("release", "repricing_off", "auth", "broker_flat", "order_route", "funds",
                           "reconciliation")}
    path = Path(data) / day / "preopen_gate.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"payload": {"day": day, "status": status, "checks": checks,
                                            "created_at": _at(clock).isoformat()}, "signature": "x"}),
                    encoding="utf-8")


def _watch(tmp_path, clock, state, verify=lambda: None, **kw):
    """One watcher poll: candidate alerts, then the watcher's own admit (once-per-key)."""
    found = ea.preopen_gate_check(tmp_path, _at(clock), state["sent"], verify=verify, **kw)
    return ea.admit(found, state, _at(clock), daily_cap=10)


def _state():
    return {"sent": {}, "last_by_kind": {}, "count": 0}


def test_funds_fail_alerts_once_with_the_fix_and_next_retry_then_recovery(tmp_path):
    state = _state()
    _write(tmp_path, "08:50", "FAIL", failed=("funds",))
    first = _watch(tmp_path, "08:51", state)
    assert len(first) == 1
    a = first[0]
    assert "FAIL (funds)" in a["subject"] and "real trading OFF" in a["subject"] and "retry 09:05" in a["subject"]
    assert "Add funds" in a["body"]
    assert "one lot needs about Rs 12,287; funds do NOT cover it; within the allocation" in a["body"]
    assert "never touches orders or LIVE_STOP" in a["body"]
    for clock in ("08:52", "09:00"):                                 # same failure: no repeat
        assert _watch(tmp_path, clock, state) == []
    _write(tmp_path, "09:05", "FAIL", failed=("funds",))
    assert _watch(tmp_path, "09:06", state) == []                    # still the same set
    _write(tmp_path, "09:20", "PASS")
    rec = _watch(tmp_path, "09:20", state)
    assert len(rec) == 1 and "PASS at 09:20 (signed result valid)" in rec[0]["subject"]
    assert _watch(tmp_path, "09:30", state) == []                    # recovery said once


def test_a_new_failure_set_alerts_again(tmp_path):
    state = _state()
    _write(tmp_path, "08:50", "FAIL", failed=("funds",))
    assert len(_watch(tmp_path, "08:51", state)) == 1
    _write(tmp_path, "09:05", "FAIL", failed=("auth", "funds"))
    again = _watch(tmp_path, "09:06", state)
    assert len(again) == 1 and "auth, funds" in again[0]["subject"] and "Approve the Upstox login" in again[0]["body"]


def test_last_retry_failure_says_off_for_the_day(tmp_path):
    state = _state()
    _write(tmp_path, "08:50", "FAIL", failed=("funds",))
    _watch(tmp_path, "08:51", state)
    _write(tmp_path, "10:20", "FAIL", failed=("funds",))
    final = _watch(tmp_path, "10:21", state)
    assert len(final) == 1
    assert "for today" in final[0]["subject"] and "No automatic retry is left today" in final[0]["body"]


def test_gate_did_not_run_alerts_after_0857(tmp_path):
    state = _state()
    assert _watch(tmp_path, "08:55", state) == []                    # the 08:50 run may still be going
    missing = _watch(tmp_path, "08:57", state)
    assert len(missing) == 1 and "DID NOT RUN" in missing[0]["subject"] and "09:05" in missing[0]["body"]
    _write(tmp_path, "09:05", "PASS")
    assert "signed result valid" in _watch(tmp_path, "09:05", state)[0]["subject"]


def test_yesterdays_artifact_counts_as_missing(tmp_path):
    state = _state()
    _write(tmp_path, "08:50", "PASS", day="2026-11-17")
    path = tmp_path / "2026-11-17" / "preopen_gate.json"
    target = tmp_path / "2026-11-18" / "preopen_gate.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    assert "DID NOT RUN" in _watch(tmp_path, "09:00", state)[0]["subject"]


def test_a_pass_the_engine_rejects_is_reported_as_off(tmp_path):
    state = _state()
    _write(tmp_path, "08:50", "PASS")
    bad = _watch(tmp_path, "08:51", state, verify=lambda: "signature mismatch")
    assert len(bad) == 1 and "NOT ACCEPTED" in bad[0]["subject"] and "signature mismatch" in bad[0]["body"]
    crash = ea.preopen_gate_check(tmp_path, _at("08:52"), {}, verify=lambda: 1 / 0)
    assert "NOT ACCEPTED" in crash[0]["subject"]                     # verify crash = not accepted


def test_unreadable_artifact_is_reported(tmp_path):
    path = tmp_path / "2026-11-18" / "preopen_gate.json"
    path.parent.mkdir(parents=True)
    path.write_text("{partial", encoding="utf-8")
    out = ea.preopen_gate_check(tmp_path, _at("09:00"), {})
    assert "UNREADABLE" in out[0]["subject"]


def test_malformed_check_entries_still_alert(tmp_path):
    """Codex 18 Nov: a non-dict check value must not crash the formatter and hide the alert."""
    path = tmp_path / "2026-11-18" / "preopen_gate.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"payload": {"day": "2026-11-18", "status": "FAIL", "created_at": _at("08:50").isoformat(),
                                            "checks": {"funds": "denied", "auth": {"ok": "yes"}, "x<script>": {}}}}),
                    encoding="utf-8")
    out = ea.preopen_gate_check(tmp_path, _at("08:51"), {})
    assert len(out) == 1 and "auth, funds, other" in out[0]["subject"]
    assert "x<script>" not in out[0]["subject"] + out[0]["body"]       # untrusted names never echoed


def test_exception_details_are_reduced_to_their_type(tmp_path):
    """Codex 18 Nov: broker response text inside an exception never reaches the email."""
    path = tmp_path / "2026-11-18" / "preopen_gate.json"
    path.parent.mkdir(parents=True)
    secret = "Bearer abc123SECRET"
    path.write_text(json.dumps({"payload": {"day": "2026-11-18", "status": "FAIL", "created_at": _at("08:50").isoformat(),
                                            "checks": {"auth": {"ok": False, "detail": f"BrokerError: 401 {secret}"},
                                                       "funds": {"ok": False, "detail": f"needs ~Rs 9 {secret}\x07"},
                                                       "reconciliation": {"ok": False,
                                                                          "detail": f"halted: {secret}"}}}}),
                    encoding="utf-8")
    body = ea.preopen_gate_check(tmp_path, _at("08:51"), {})[0]["body"]
    assert secret not in body and "\x07" not in body                  # no artifact text copied
    assert body.count("failed (full detail in logs") == 3


def test_last_retry_running_is_not_final_until_its_result_or_deadline(tmp_path):
    """Codex 18 Nov (round 2): at 10:21 the 10:20 run may still be going; 'final' waits for its
    result (created 10:20) or for 10:31."""
    state = _state()
    _write(tmp_path, "10:05", "FAIL", failed=("funds",))
    running = _watch(tmp_path, "10:21", state)
    assert len(running) == 1 and "for today" not in running[0]["subject"]
    assert "(10:20) is running" in running[0]["body"]
    assert _watch(tmp_path, "10:25", state) == []
    late = _watch(tmp_path, "10:31", state)
    assert len(late) == 1 and "for today" in late[0]["subject"]


def test_a_late_poll_never_announces_a_past_retry(tmp_path):
    """Codex 18 Nov: watcher asleep until 10:30 with only the 08:50 FAIL on disk."""
    _write(tmp_path, "08:50", "FAIL", failed=("funds",))
    out = ea.preopen_gate_check(tmp_path, _at("10:30"), {})
    assert "09:05" not in out[0]["subject"] + out[0]["body"]
    out = ea.preopen_gate_check(tmp_path, _at("10:40"), {})
    assert "for today" in out[0]["subject"] and "09:05" not in out[0]["subject"] + out[0]["body"]


def test_a_clean_pass_sends_nothing(tmp_path):
    _write(tmp_path, "08:50", "PASS")
    assert _watch(tmp_path, "08:51", _state()) == []


def test_recovery_mentions_live_stop_when_present(tmp_path):
    state = _state()
    _write(tmp_path, "08:50", "FAIL", failed=("funds",))
    _watch(tmp_path, "08:51", state)
    (tmp_path / "LIVE_STOP").write_text("x", encoding="utf-8")
    _write(tmp_path, "09:05", "PASS")
    rec = _watch(tmp_path, "09:05", state)[0]
    assert "LIVE_STOP present" in rec["subject"] and "STILL BLOCKED" in rec["body"]
    assert (tmp_path / "LIVE_STOP").exists()                          # never touched


@pytest.mark.parametrize("when,kw", [
    (_at("08:50"), {}),                                              # before the window
    (_at("10:46"), {}),                                              # after the window
    (datetime(2026, 11, 21, 9, 0, tzinfo=IST), {}),                  # Saturday
    (_at("09:00"), {"holidays": ("2026-11-18",)}),                   # exchange holiday
    (_at("09:00"), {"live": False}),                                 # PAPER_MODE=true: gate not needed
])
def test_quiet_outside_the_live_window(tmp_path, when, kw):
    _write(tmp_path, "08:50", "FAIL", failed=("funds",))
    assert ea.preopen_gate_check(tmp_path, when, {}, **kw) == []


def test_gate_alerts_are_ops_kind_so_never_capped_or_cooled_down():
    assert "OPS" in ea.CAP_EXEMPT and ea.COOLDOWN["OPS"] == timedelta(0)


def test_watcher_runs_the_gate_check_before_other_checks_and_isolated():
    source = (ROOT / "scripts" / "early_alerts.py").read_text(encoding="utf-8")
    loop = source[source.index("while True:"):]
    assert loop.index("preopen_gate_check") < loop.index("supervise_collector")
    assert "gate check failed" in loop                               # its own try/except
    assert "live=not settings.live.paper_mode" in loop
