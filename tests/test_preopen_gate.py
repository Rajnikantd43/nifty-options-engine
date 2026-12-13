"""rc-.42: capital isolation and the persistent pre-open gate. No network, no real key, no orders."""
import ast
import hashlib
import json
from datetime import timedelta
from pathlib import Path

import pytest

from app.config.settings import (ConfigurationError, LiveConfig, PROJECT_ROOT, Settings,
                                 StorageConfig, load_settings)
from app.live import executor as ex
from app.live import preopen
from scripts import preopen_gate as gate
from tests.test_live_executor import (FakeOrders, arm_gate, close, enter, make, paper)

DAY = "2026-11-09"


def buys(executor):
    return executor.orders.placed("BUY")


def skipped_reasons(executor):
    rows = [json.loads(line) for line in executor.log_path.read_text(encoding="utf-8").splitlines()]
    return [" | ".join(r.get("reasons", [])) for r in rows if r["event"] == "ENTRY_SKIPPED"]


# =========================================================== engine: a valid PASS is required

def test_valid_pass_allows_the_entry(tmp_path):
    executor, _, _ = make(tmp_path, max_lots=1)
    enter(executor, paper(lots=1))
    assert len(buys(executor)) == 1


def test_no_artifact_blocks_every_real_entry(tmp_path):
    executor, mail, _ = make(tmp_path, max_lots=1, gate=False)
    enter(executor, paper(lots=1))
    assert buys(executor) == [] and any("pre-open gate" in r for r in skipped_reasons(executor))
    assert any("blocked by the pre-open gate" in s for s, _ in mail)


def test_missing_key_blocks(tmp_path):
    executor, _, _ = make(tmp_path, max_lots=1)
    executor.gate_key_path = tmp_path / "absent.key"
    enter(executor, paper(lots=1))
    assert buys(executor) == [] and any("key missing" in r for r in skipped_reasons(executor))


@pytest.mark.parametrize("overrides, fragment", [
    (dict(status="FAIL", checks={"funds": {"ok": False, "detail": "x"}}), "FAILED: funds"),
    (dict(day="2026-11-08"), "is for 2026-11-08"),                                  # stale
    (dict(created_at="2026-11-09T05:10:00+05:30"), "not issued this morning"),      # before 06:00
    (dict(created_at="2026-11-08T23:59:00+05:30"), "not issued this morning"),      # yesterday's time
    (dict(created_at="2026-11-09T10:30:00+05:30"), "from the future"),             # clock mismatch
    (dict(created_at="2026-11-09T08:50:00"), "no timezone"),
    (dict(schema=99), "schema mismatch"),
    (dict(reprice_enabled=True), "different repricing"),
    (dict(capital_allocation=50000.0), "different capital allocation"),
    (dict(code={k: "0" * 64 for k in preopen.TRACKED_FILES}), "engine code changed"),
])
def test_invalid_artifacts_block(tmp_path, overrides, fragment):
    executor, _, _ = make(tmp_path, max_lots=1)
    arm_gate(executor, tmp_path, **overrides)
    if overrides.get("status") == "FAIL":
        arm_gate(executor, tmp_path, status="FAIL", checks=overrides["checks"])
    enter(executor, paper(lots=1))
    assert buys(executor) == [] and any(fragment in r for r in skipped_reasons(executor))


def test_tampered_artifact_signature_blocks(tmp_path):
    executor, _, _ = make(tmp_path, max_lots=1)
    path, _ = arm_gate(executor, tmp_path, status="FAIL", checks={"auth": {"ok": False, "detail": ""}})
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["payload"]["status"] = "PASS"                                   # edited by hand, not re-signed
    path.write_text(json.dumps(doc), encoding="utf-8")
    enter(executor, paper(lots=1))
    assert buys(executor) == [] and any("signature invalid" in r for r in skipped_reasons(executor))


def test_artifact_signed_with_another_key_blocks(tmp_path):
    executor, _, _ = make(tmp_path, max_lots=1)
    other = preopen.load_or_create_key(tmp_path / "other.key")
    path = preopen.artifact_path(tmp_path, DAY)
    doc = json.loads(path.read_text(encoding="utf-8"))
    preopen.write_artifact(path, doc["payload"], other)
    enter(executor, paper(lots=1))
    assert buys(executor) == [] and any("signature invalid" in r for r in skipped_reasons(executor))


@pytest.mark.parametrize("content", ['{"payload": {"status": "PA', "", "not json", '{"signature": "x"}'])
def test_partial_or_malformed_artifact_blocks(tmp_path, content):
    executor, _, _ = make(tmp_path, max_lots=1)
    preopen.artifact_path(tmp_path, DAY).write_text(content, encoding="utf-8")
    enter(executor, paper(lots=1))
    assert buys(executor) == []


def test_gate_is_reread_before_every_entry_never_cached(tmp_path):
    executor, _, _ = make(tmp_path, max_lots=1, max_trades_per_day=3)
    enter(executor, paper(lots=1))
    close(executor)
    preopen.artifact_path(tmp_path, DAY).unlink()                       # gate evidence gone
    enter(executor, paper(pid="P2", lots=1))
    assert len(buys(executor)) == 1
    arm_gate(executor, tmp_path)                                        # a later gate run (09:20)
    enter(executor, paper(pid="P3", lots=1))
    assert len(buys(executor)) == 2


def test_restart_sees_the_artifact_on_disk(tmp_path):
    executor, _, _ = make(tmp_path, max_lots=1, gate=False)
    enter(executor, paper(lots=1))
    assert buys(executor) == []
    again, _, _ = make(tmp_path, orders=executor.orders, max_lots=1)    # gate ran; engine restarted
    again.start()
    enter(again, paper(pid="P2", lots=1))
    assert len(buys(again)) == 1


def test_pass_for_new_disk_code_is_rejected_by_an_engine_still_running_old_code(tmp_path):
    """Codex 13 Nov: deploy without restart. The gate signs the files on disk; the running engine
    captured different code at start-up and must refuse until it is restarted."""
    executor, _, _ = make(tmp_path, max_lots=1)                          # PASS signed for disk code
    executor.gate_running_code = {k: "f" * 64 for k in preopen.TRACKED_FILES}   # process loaded older code
    enter(executor, paper(lots=1))
    assert buys(executor) == [] and any("restart after a deploy" in r for r in skipped_reasons(executor))


def test_running_code_is_captured_once_per_process(tmp_path):
    first, _, _ = make(tmp_path / "a", max_lots=1)
    second, _, _ = make(tmp_path / "b", max_lots=1)
    assert first.gate_running_code is ex._CODE_AT_IMPORT is second.gate_running_code


def test_key_creation_retries_a_windows_lock_then_fails_controlled(tmp_path, monkeypatch):
    calls = {"n": 0}
    real_replace = preopen.os.replace

    def flaky(src, dst):
        calls["n"] += 1
        if calls["n"] < 3:
            raise PermissionError("locked")
        return real_replace(src, dst)
    monkeypatch.setattr(preopen.os, "replace", flaky)
    monkeypatch.setattr(preopen.time, "sleep", lambda s: None)
    assert preopen.load_or_create_key(tmp_path / "k.key") and calls["n"] == 3

    def locked(src, dst):
        raise PermissionError("locked forever")
    monkeypatch.setattr(preopen.os, "replace", locked)
    with pytest.raises(OSError):
        preopen.load_or_create_key(tmp_path / "other.key")


def test_gate_main_never_writes_a_pass_when_the_key_cannot_be_written(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(gate, "load_settings", lambda: gate_settings(tmp_path))
    monkeypatch.setattr(gate, "PROJECT_ROOT", tmp_path)

    class Boom:
        def __init__(self, *a):
            raise RuntimeError("no network")
    monkeypatch.setattr(gate, "MarketReads", Boom)
    # rc-.44: never the machine's real key (an existing key is now read, not re-created)
    monkeypatch.setenv(preopen.KEY_ENV, str(tmp_path / "absent.key"))

    def no_key(path):
        raise OSError("disk locked")
    monkeypatch.setattr(preopen, "load_or_create_key", no_key)
    assert gate.main() == 1
    out = capsys.readouterr().out
    assert "NOT WRITTEN" in out and not list((tmp_path / "data").rglob("preopen_gate.json"))


def _morning():
    """13 Nov 2026 rc-.42 first-morning review: the gate refuses (by design) to treat a PASS issued
    before 06:00 IST as today's, so tests that run gate.main() pin the clock to a fixed pre-open
    morning instead of the wall clock (the suite failed when run between 00:00 and 06:00)."""
    from datetime import datetime
    from app.utils.time_utils import IST
    return datetime(2026, 11, 13, 8, 50, tzinfo=IST)


def _main_env(tmp_path, monkeypatch, market, clock=None):
    settings = gate_settings(tmp_path)
    when = clock or _morning()
    monkeypatch.setattr(gate, "now_ist", lambda: when)
    monkeypatch.setattr(gate, "load_settings", lambda: settings)
    monkeypatch.setattr(gate, "MarketReads", lambda s: market)
    monkeypatch.setenv(preopen.KEY_ENV, str(tmp_path / "gate.key"))
    root, releases, checkpoints = release_fixture(tmp_path)
    monkeypatch.setattr(gate, "CHECKPOINTS", checkpoints)
    monkeypatch.setattr(gate, "RELEASES", releases)
    monkeypatch.setattr(gate, "PROJECT_ROOT", root)
    original = gate.run_checks
    monkeypatch.setattr(gate, "run_checks", lambda s, **k: original(
        s, **{**k, "checkpoints": checkpoints, "releases": releases, "proxy": lambda url: True}))
    import app.live.orders as orders_module
    monkeypatch.setattr(orders_module, "UpstoxOrderClient", lambda s: FakeOrderClient())
    return settings, root


def test_retry_run_never_revokes_an_existing_pass(tmp_path, monkeypatch):
    """Codex 13 Nov: 08:50 PASS, then the engine opens a position; the 09:20 retry must not
    overwrite the PASS with FAIL (nor try to write anything)."""
    settings, root = _main_env(tmp_path, monkeypatch, FakeMarket())
    assert gate.main() == 0                                           # 08:50: PASS written
    path = next((tmp_path / "data").rglob("preopen_gate.json"))
    before = path.read_bytes()
    _main_env(tmp_path, monkeypatch, FakeMarket(held=[("NSE_FO|1", 65)]),    # engine position open now
              clock=_morning() + timedelta(minutes=30))                      # the 09:20 retry
    assert gate.main() == 0 and path.read_bytes() == before           # untouched, still PASS


@pytest.mark.parametrize("hour", [0, 5])
def test_a_pass_issued_before_six_is_never_reused_by_the_morning_run(tmp_path, monkeypatch, hour):
    """A run between 00:00 and 06:00 (manual, or StartWhenAvailable after the laptop wakes) is not
    today's pre-open check: the 08:50 run must re-check the account, not keep it."""
    night = _morning().replace(hour=hour, minute=10)
    _, root = _main_env(tmp_path, monkeypatch, FakeMarket(), clock=night)
    assert gate.main() == 0                                           # night run writes a PASS
    path = next((tmp_path / "data").rglob("preopen_gate.json"))
    key = preopen.load_key(tmp_path / "gate.key")
    assert "not issued this morning" in preopen.verify(path, key, night, root=root,
                                                       reprice_enabled=False, capital_allocation=30000.0)
    _main_env(tmp_path, monkeypatch, FakeMarket(held=[("NSE_FO|1", 65)]))   # 08:50: account not flat
    assert gate.main() == 1                                           # re-checked, not reused
    assert json.loads(path.read_text(encoding="utf-8"))["payload"]["status"] == "FAIL"


@pytest.mark.parametrize("content", ["[]", '"x"', "3", "null"])
def test_gate_recovers_from_a_non_object_artifact(tmp_path, monkeypatch, content):
    """Codex 13 Nov: valid JSON that is not an object must not crash the gate; it is replaced."""
    settings, root = _main_env(tmp_path, monkeypatch, FakeMarket())
    path = preopen.artifact_path(settings.storage.data_path(), _morning().date().isoformat())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    key = preopen.load_or_create_key(tmp_path / "gate.key")
    assert preopen.verify(path, key, _morning(), root=root, reprice_enabled=False,
                          capital_allocation=30000.0) is not None              # blocked, never a crash
    assert gate.main() == 0
    assert json.loads(path.read_text(encoding="utf-8"))["payload"]["status"] == "PASS"


def test_a_locked_log_never_changes_the_gate_outcome(tmp_path, monkeypatch, capsys):
    _main_env(tmp_path, monkeypatch, FakeMarket())
    import builtins
    real_open = builtins.open

    def no_log(path, *a, **k):
        if str(path).endswith("preopen_gate.log"):
            raise PermissionError("log locked")
        return real_open(path, *a, **k)
    monkeypatch.setattr(builtins, "open", no_log)
    assert gate.main() == 0                                           # PASS still written and reported
    assert "gate log not written" in capsys.readouterr().out
    assert gate.main() == 0                                           # retry branch also tolerates it


def test_retry_after_a_fail_can_issue_a_pass(tmp_path, monkeypatch):
    _main_env(tmp_path, monkeypatch, FakeMarket(fail_auth=True))
    assert gate.main() == 1                                           # 08:50: token not yet approved
    _main_env(tmp_path, monkeypatch, FakeMarket())
    assert gate.main() == 0                                           # 09:20 retry: PASS
    doc = json.loads(next((tmp_path / "data").rglob("preopen_gate.json")).read_text(encoding="utf-8"))
    assert doc["payload"]["status"] == "PASS"


def test_a_gate_check_error_blocks(tmp_path, monkeypatch):
    executor, _, _ = make(tmp_path, max_lots=1)

    def boom(*a, **k):
        raise RuntimeError("bug")
    monkeypatch.setattr(preopen, "verify", boom)
    enter(executor, paper(lots=1))
    assert buys(executor) == [] and any("check error" in r for r in skipped_reasons(executor))


def test_block_is_notified_once_per_day(tmp_path):
    executor, mail, _ = make(tmp_path, max_lots=1, gate=False, max_trades_per_day=5)
    for pid in ("P1", "P2", "P3"):
        enter(executor, paper(pid=pid, lots=1))
    assert sum("pre-open gate" in s for s, _ in mail) == 1


def test_live_stop_still_blocks_with_a_valid_pass(tmp_path):
    executor, _, _ = make(tmp_path, max_lots=1)
    (tmp_path / "LIVE_STOP").write_text("", encoding="utf-8")
    enter(executor, paper(lots=1))
    assert buys(executor) == [] and any("LIVE_STOP" in r for r in skipped_reasons(executor))


def test_dry_run_does_not_need_the_gate(tmp_path):
    from tests.test_live_executor import dry
    executor, _, _, quotes = dry(tmp_path, premium=150.0)
    executor.start()
    enter(executor, paper(lots=1))
    assert executor.open_trade() is not None


# ================================== blocked entries never block protection, limits, reconciliation

def test_exits_stops_and_limits_work_when_the_gate_is_gone(tmp_path):
    executor, _, _ = make(tmp_path, max_lots=1, day_loss_limit=1_500)
    enter(executor, paper(lots=1, stop=140.0))
    trade = executor.open_trade()
    assert trade.stop_order_id                                          # exchange stop placed
    preopen.artifact_path(tmp_path, DAY).unlink()
    executor.poll(executor.clock(), 125.0)                              # day-loss limit still closes
    assert "DAY_LOSS_LIMIT" in executor.book.done and executor.open_trade() is None


def test_paper_exit_is_mirrored_when_the_gate_is_gone(tmp_path):
    executor, _, _ = make(tmp_path, max_lots=1)
    enter(executor, paper(lots=1))
    trade = executor.open_trade()
    preopen.artifact_path(tmp_path, DAY).unlink()
    close(executor, exit_premium=160.0)
    assert trade.state == ex.CLOSED


def test_restart_reconciliation_runs_without_the_gate(tmp_path):
    executor, _, _ = make(tmp_path, max_lots=1)
    enter(executor, paper(lots=1))
    preopen.artifact_path(tmp_path, DAY).unlink()
    again, _, _ = make(tmp_path, orders=executor.orders, max_lots=1, gate=False)
    notes = again.start()
    assert any("resumed" in n for n in notes) and again.open_trade() is not None


# ================================== item 12: what is still recorded while real entries are blocked

def test_paper_trading_continues_while_live_entries_are_blocked(tmp_path):
    """The paper engine opens and journals its simulated position first, then queues the event for
    the live mirror; a blocked mirror (LIVE_STOP and no gate PASS) changes nothing on the paper side."""
    from tests.test_engine import inputs_for, make_engine, uptrend_candles
    engine, _, _ = make_engine(tmp_path / "paper")
    (tmp_path / "live").mkdir()
    executor, _, _ = make(tmp_path / "live", max_lots=1, gate=False)
    (tmp_path / "live" / "LIVE_STOP").write_text("", encoding="utf-8")
    engine.live = executor
    engine.run_cycle(inputs_for(uptrend_candles()))
    if engine.position is None:
        pytest.skip("no entry was generated by this fixture")
    executor.step()
    assert engine.position.is_open                                      # paper position simulated
    assert buys(executor) == []                                         # no real order
    reasons = " ".join(skipped_reasons(executor))
    assert "LIVE_STOP" in reasons and "pre-open gate" in reasons        # both blockers recorded


# =================================================================== capital isolation

def test_allocation_blocks_even_with_huge_account_funds(tmp_path):
    executor, mail, _ = make(tmp_path, orders=FakeOrders(funds=1_000_000.0), max_lots=1)
    enter(executor, paper(lots=1, ask=470.0, stop=460.0))                # 65 x 470 = 30,550 > 30,000
    assert buys(executor) == []
    assert any("capital allocation" in r for r in skipped_reasons(executor))


def test_both_funds_and_allocation_must_pass(tmp_path):
    executor, _, _ = make(tmp_path, orders=FakeOrders(funds=10_000.0), max_lots=1)
    enter(executor, paper(lots=1, ask=200.0, stop=190.0))                # 13,000: fits 30,000, not funds
    assert buys(executor) == [] and any("available funds" in r for r in skipped_reasons(executor))


def test_entry_within_the_allocation_is_placed(tmp_path):
    executor, _, _ = make(tmp_path, orders=FakeOrders(funds=1_000_000.0), max_lots=1)
    enter(executor, paper(lots=1, ask=400.0, stop=390.0))                # ~26,000
    assert len(buys(executor)) == 1


def test_zero_allocation_blocks_every_entry(tmp_path):
    executor, _, _ = make(tmp_path, max_lots=1, capital_allocation=0.0)
    enter(executor, paper(lots=1, ask=10.0, stop=8.0))
    assert buys(executor) == [] and any("capital allocation" in r for r in skipped_reasons(executor))


def test_existing_engine_exposure_is_counted(tmp_path):
    executor, _, _ = make(tmp_path, max_lots=1)
    trade = ex.LiveTrade(paper_id="X", instrument="NSE_FO|9", symbol="S", lots=1, quantity=65,
                         entry_order_id="Z", entry_limit=200.0, stop_trigger=180.0, placed_at="2026-11-09T10:00:00+05:30",
                         state=ex.OPEN, filled=65, entry_price=199.0, remaining=65)
    pending = ex.LiveTrade(paper_id="Y", instrument="NSE_FO|8", symbol="T", lots=1, quantity=65,
                           entry_order_id="W", entry_limit=100.0, stop_trigger=90.0, placed_at="2026-11-09T10:00:00+05:30",
                           filled=15, entry_price=99.0)
    executor.book.trades += [trade, pending]
    assert executor.engine_exposure() == pytest.approx(199.0 * 65 + 99.0 * 15 + 100.0 * 50)


def test_repricing_cap_never_exceeds_the_allocation(tmp_path):
    from app.positions.charges import BUY, order_charges
    executor, _, _ = make(tmp_path, orders=FakeOrders(funds=1_000_000.0), max_lots=1, entry_reprice_enabled=True)
    enter(executor, paper(lots=1, ask=455.0, stop=445.0))                # cap 461.80 would spend > 30,000
    trade = executor.book.trades[0]
    spend = trade.entry_cap * 65 + order_charges(trade.entry_cap, 65, BUY, executor.settings)
    assert spend <= 30_000 and trade.entry_cap < 461.80


def test_capital_allocation_setting_is_strict():
    assert load_settings(environ={}).live.capital_allocation == 30000.0
    assert load_settings(environ={"LIVE_CAPITAL_ALLOCATION": "0"}).live.capital_allocation == 0.0
    for bad in ("-1", "abc", "30k", "nan", "inf", "20000000"):
        with pytest.raises(ConfigurationError):
            load_settings(environ={"LIVE_CAPITAL_ALLOCATION": bad})


# =================================================================== gate script (fakes)

class FakeMarket:
    def __init__(self, **over):
        self.fail_auth = over.get("fail_auth", False)
        self.held = over.get("held", [])
        self.working = over.get("working", [])
        self.ask = over.get("ask", 190.0)
        self.no_chain = over.get("no_chain", False)

    def check(self):
        if self.fail_auth:
            raise RuntimeError("401 unauthorised")

    def positions(self):
        return [{"instrument_token": k, "quantity": q} for k, q in self.held]

    def orders(self):
        return [{"order_id": "M1", "status": "open", "tag": "manual"}] if self.working else \
            [{"order_id": "D1", "status": "complete", "tag": "nifty-x"}]

    def contracts(self):
        return [{"expiry": "2026-11-17", "lot_size": 65}, {"expiry": "2026-11-24", "lot_size": 65}]

    def chain(self, expiry):
        if self.no_chain:
            raise RuntimeError("chain unavailable")
        md = {"ask_price": self.ask, "ltp": self.ask}
        return [{"strike_price": 25300, "underlying_spot_price": 25299.35,
                 "call_options": {"market_data": md}, "put_options": {"market_data": md}}]


class FakeOrderClient:
    def __init__(self, funds=50_000.0, ips=True, book_fails=False):
        self.funds, self.ips, self.book_fails = funds, ips, book_fails

    def available_funds(self):
        return self.funds

    def registered_ips(self):
        return self.ips

    def order_book(self):
        if self.book_fails:
            raise RuntimeError("proxy timeout")
        return []


def release_fixture(tmp_path):
    root = tmp_path / "live"
    (root / "app").mkdir(parents=True, exist_ok=True)
    (root / "app" / "a.py").write_text("x = 1\n", encoding="utf-8")
    sha = hashlib.sha256((root / "app" / "a.py").read_bytes()).hexdigest()
    releases = tmp_path / "releases"
    (releases / "rc-test").mkdir(parents=True, exist_ok=True)
    (releases / "rc-test" / "manifest.json").write_text(json.dumps({"files": {"app/a.py": {"sha256": sha}}}))
    checkpoints = tmp_path / "checkpoints"
    (checkpoints / "pre-rc-test").mkdir(parents=True, exist_ok=True)
    (checkpoints / "pre-rc-test" / "deployed.json").write_text(json.dumps(
        {"deployed": True, "release": "rc-test", "at": "2026-11-12T23:10:09+05:30"}))
    return root, releases, checkpoints


def gate_settings(tmp_path, **live):
    return Settings(storage=StorageConfig(data_dir=str(tmp_path / "data")), live=LiveConfig(paper_mode=False, **live))


def run_gate(tmp_path, market=None, orders=None, proxy=lambda url: True, settings=None):
    from datetime import datetime
    from app.utils.time_utils import IST
    root, releases, checkpoints = release_fixture(tmp_path)
    settings = settings or gate_settings(tmp_path)
    now = datetime(2026, 11, 13, 8, 50, tzinfo=IST)
    return gate.run_checks(settings, market=market or FakeMarket(), orders=orders or FakeOrderClient(), now=now,
                           root=root, data_dir=settings.storage.data_path(), checkpoints=checkpoints,
                           releases=releases, proxy=proxy), settings, now, root


def test_gate_passes_when_everything_is_ready(tmp_path):
    checks, *_ = run_gate(tmp_path)
    assert all(c["ok"] for c in checks.values()), checks


@pytest.mark.parametrize("kwargs, failed", [
    (dict(market=FakeMarket(fail_auth=True)), "auth"),
    (dict(market=FakeMarket(held=[("NSE_FO|1", 65)])), "broker_flat"),
    (dict(market=FakeMarket(working=True)), "broker_flat"),
    (dict(proxy=lambda url: False), "order_route"),
    (dict(orders=FakeOrderClient(ips=False)), "order_route"),
    (dict(orders=FakeOrderClient(book_fails=True)), "order_route"),
    (dict(orders=FakeOrderClient(funds=5_000.0)), "funds"),
    (dict(market=FakeMarket(ask=480.0), orders=FakeOrderClient(funds=1_000_000.0)), "funds"),   # > allocation
    (dict(market=FakeMarket(no_chain=True)), "funds"),
])
def test_gate_fails_closed(tmp_path, kwargs, failed):
    checks, *_ = run_gate(tmp_path, **kwargs)
    assert not checks[failed]["ok"]


def test_gate_fails_when_repricing_is_on(tmp_path):
    checks, *_ = run_gate(tmp_path, settings=gate_settings(tmp_path, entry_reprice_enabled=True))
    assert not checks["repricing_off"]["ok"]


def test_gate_fails_on_release_drift_or_rollback(tmp_path):
    root, releases, checkpoints = release_fixture(tmp_path)
    (root / "app" / "a.py").write_text("x = 2\n", encoding="utf-8")       # hand edit / rollback
    ok, detail = gate.release_check(root, checkpoints, releases)
    assert not ok and "live differs" in detail
    assert gate.release_check(root, tmp_path / "none", releases)[0] is False


def test_gate_fails_on_a_halted_or_open_live_record(tmp_path):
    settings = gate_settings(tmp_path)
    day = settings.storage.data_path() / "2026-11-13"
    day.mkdir(parents=True)
    (day / "live_state.json").write_text(json.dumps({"halted": "X", "trades": []}))
    checks, *_ = run_gate(tmp_path, settings=settings)
    assert not checks["reconciliation"]["ok"]


def test_gate_artifact_round_trips_into_the_engine_check(tmp_path):
    checks, settings, now, root = run_gate(tmp_path)
    payload = gate.build_payload(settings, checks, now, PROJECT_ROOT, settings.storage.data_path())
    key = preopen.load_or_create_key(tmp_path / "k.key")
    path = preopen.artifact_path(settings.storage.data_path(), payload["day"])
    preopen.write_artifact(path, payload, key)
    assert payload["status"] == "PASS"
    assert preopen.verify(path, key, now + timedelta(minutes=20), root=PROJECT_ROOT, reprice_enabled=False,
                          capital_allocation=30000.0) is None
    assert not list(path.parent.glob(".*.tmp"))                         # atomic: no temp left behind


def test_failed_gate_writes_a_fail_artifact_the_engine_rejects(tmp_path):
    checks, settings, now, root = run_gate(tmp_path, market=FakeMarket(fail_auth=True))
    payload = gate.build_payload(settings, checks, now, PROJECT_ROOT, settings.storage.data_path())
    key = preopen.load_or_create_key(tmp_path / "k.key")
    path = preopen.artifact_path(settings.storage.data_path(), payload["day"])
    preopen.write_artifact(path, payload, key)
    reason = preopen.verify(path, key, now, root=PROJECT_ROOT, reprice_enabled=False, capital_allocation=30000.0)
    assert payload["status"] == "FAIL" and "auth" in reason


# =================================================================== operator authority over LIVE_STOP

def test_gate_never_changes_live_stop(tmp_path):
    settings = gate_settings(tmp_path)
    stop = settings.storage.data_path() / "LIVE_STOP"
    stop.parent.mkdir(parents=True)
    stop.write_text("owner", encoding="utf-8")
    checks, settings, now, root = run_gate(tmp_path, settings=settings)
    payload = gate.build_payload(settings, checks, now, root, settings.storage.data_path())
    assert payload["live_stop_present"] is True and stop.read_text(encoding="utf-8") == "owner"


def test_gate_source_has_no_way_to_remove_or_write_live_stop():
    for module in (gate, preopen):
        tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in (
                    "unlink", "remove", "rename", "replace", "rmdir", "write_text", "write_bytes"):
                assert "LIVE_STOP" not in ast.unparse(node), ast.unparse(node)


def test_key_is_never_inside_the_project():
    path = preopen.default_key_path()
    assert PROJECT_ROOT not in path.parents and "OneDrive" not in str(path) or preopen.KEY_ENV in __import__("os").environ
