"""28 Oct 2026 strategy factory: invented strategies are data in a fixed language, tested
in-sample with a bar that tightens with every attempt, and run out-of-sample once.
Synthetic inputs; no AI call, no history read."""
import json

import pytest

from research import screen
from research.factory import execute, run, spec as sp

BASE = {"name": "n", "rationale": "r", "direction": "LONG", "entry_window": ["09:30", "10:00"],
        "conditions": [{"feature": "gap_pct", "op": "<=", "value": -0.5}], "stop_atr": 1.0,
        "target_atr": 2.0, "exit_clock": "11:00", "vehicle": "BUY"}


@pytest.fixture(autouse=True)
def no_history(monkeypatch):
    monkeypatch.setattr(execute, "feature_percentiles", lambda: {"rv_iv": {"p10": 0.3, "p50": 0.55, "p90": 0.9}})


def variant(**changes):
    return {**BASE, **changes}


# ------------------------------------------------------------- language
@pytest.mark.parametrize("bad", [
    variant(conditions=[{"feature": "future_close", "op": ">", "value": 1}]),     # not in vocabulary
    variant(conditions=[{"feature": "rsi14", "op": ">", "value": 150}]),          # out of range
    variant(conditions=[]), variant(conditions=[BASE["conditions"][0]] * 5),
    variant(entry_window=["09:15", "10:00"]), variant(entry_window=["10:00", "09:30"]),
    variant(entry_window=["09:31", "10:00"]), variant(exit_clock="09:55"), variant(exit_clock="15:25"),
    variant(stop_atr=0.1), variant(target_atr=50), variant(vehicle="NAKED_SELL"),
    variant(weekdays=["Sat"]), {**BASE, "code": "import os"}, variant(direction="BOTH"),
])
def test_specs_outside_the_language_are_rejected(bad):
    with pytest.raises(sp.SpecError):
        sp.validate(bad)


def test_hash_ignores_name_rationale_and_condition_order():
    two = [{"feature": "rsi14", "op": "<", "value": 30}, {"feature": "gap_pct", "op": "<=", "value": -0.5}]
    a = sp.validate(variant(conditions=two))
    b = sp.validate(variant(conditions=list(reversed(two)), name="other", rationale="other"))
    assert sp.spec_hash(a) == sp.spec_hash(b) and sp.family(a) == "LONG:BUY:gap_pct+rsi14"
    assert sp.spec_hash(a) != sp.spec_hash(sp.validate(variant(conditions=two, stop_atr=1.5)))


def test_text_conditions_are_normalised_then_validated():
    spec = sp.validate(run.normalise(variant(conditions=["gap_pct <= -0.5", "rsi14 < 30"])))
    assert {c["feature"] for c in spec["conditions"]} == {"gap_pct", "rsi14"}
    with pytest.raises(sp.SpecError):
        sp.validate(run.normalise(variant(conditions=["close_tomorrow > 1"])))


# ------------------------------------------------------------- execution
def synthetic_market(monkeypatch):
    """One Wednesday; the condition first holds on the 10:00 bar."""
    bars, price = [], 22000.0
    for i in range(75):
        clock = f"{9 + (15 + 5 * i) // 60:02d}:{(15 + 5 * i) % 60:02d}"
        bars.append((f"2025-06-11T{clock}:00+05:30", price, price + 10, price - 10, price + 2))
        price += 2
    day = screen.Day("2025-06-11", bars, [20.0] * 75, [21900.0] * 75, 22100.0, 150.0, None)
    feats = [{"gap_pct": -0.45, "dte": 1, "rsi14": 80.0 if bars[i][0][11:16] >= "10:00" else 50.0} for i in range(75)]
    monkeypatch.setattr(execute, "market", lambda: {"2025-06-11": (day, feats)})
    return day


def test_entry_is_the_first_bar_meeting_every_condition_and_one_per_day(monkeypatch):
    day = synthetic_market(monkeypatch)
    spec = sp.validate(variant(conditions=[{"feature": "rsi14", "op": ">", "value": 70}],
                               entry_window=["09:30", "10:30"]))
    (trade,) = execute.signals(spec, ("2025-01-01", "2025-12-31"))
    assert trade["time"] == "10:00" and trade["entry"] == day.bars[day.index_of("10:00")][4]
    assert trade["direction"] == "LONG" and trade["risk"] == 20.0
    assert execute.signals(spec, ("2025-07-01", "2025-12-31")) == []                     # outside window
    assert execute.signals(sp.validate(variant(weekdays=["Mon"])), ("2025-01-01", "2025-12-31")) == []
    never = sp.validate(variant(conditions=[{"feature": "vix", "op": ">", "value": 20}]))
    assert execute.signals(never, ("2025-01-01", "2025-12-31")) == []                    # missing feature = false


def test_is_gate_tightens_with_every_attempt():
    good = {"n": 120, "mean_R": 0.2, "mean_net": 150.0, "p": 0.004, "halves_positive": True}
    assert execute.is_pass(good, 1) and execute.is_pass(good, 2)
    assert not execute.is_pass(good, 3)                                     # alpha_3 = 0.00338 < 0.004
    assert not execute.is_pass({**good, "halves_positive": False}, 1)
    assert not execute.is_pass({**good, "n": 59}, 1)
    assert not execute.is_pass({**good, "mean_net": -1.0}, 1)


def test_alpha_spending_stays_within_the_budget_however_long_the_search():
    # Review R4: 0.05/k sums to about 0.259 by attempt 100; the spending schedule never exceeds 0.05.
    assert sum(0.05 / k for k in range(1, 101)) > 0.25
    assert sum(execute.alpha_at(k) for k in range(1, 100_001)) < execute.ALPHA
    assert sum(execute.alpha_at(k) for k in range(1, 100_001)) == pytest.approx(execute.ALPHA, rel=1e-4)
    assert all(execute.alpha_at(k + 1) < execute.alpha_at(k) for k in range(1, 50))


def test_stats_are_one_sided_and_split_into_halves():
    priced = [{"R": r, "net": r * 100} for r in [0.5, 0.4, 0.6, 0.5, -0.1, 0.3]]
    s = execute.stats(priced)
    assert s["n"] == 6 and s["mean_R"] > 0 and s["p"] < 0.01 and s["halves_positive"]
    assert execute.stats([])["mean_R"] is None


# ------------------------------------------------------------- nightly cycle
def fake_results(monkeypatch, passing=()):
    calls = []

    def evaluate(spec, window):
        calls.append((spec["stop_atr"], tuple(window)))
        good = spec["stop_atr"] in passing
        return {"window": list(window), "signals": 100, "unpriced": 0, "n": 100,
                "mean_R": 0.3 if good else -0.2, "mean_net": 200.0 if good else -150.0, "total_net": 0,
                "win_rate": 0.5, "t": 4.0, "p": 1e-6 if good else 0.9, "halves_positive": good}
    monkeypatch.setattr(execute, "evaluate", evaluate)
    return calls


def transport_with(items, seen=None):
    def send(system, user, ai):
        if seen is not None:
            seen.append(json.loads(user))
        return json.dumps({"strategies": items})
    return send


def test_cycle_records_rejections_tests_and_one_oos_run(tmp_path, monkeypatch):
    calls = fake_results(monkeypatch, passing=(1.5,))
    ideas = [variant(stop_atr=1.0), variant(stop_atr=1.5, vehicle="ITM"),
             variant(conditions=[{"feature": "tomorrow", "op": ">", "value": 1}])]
    report = run.cycle("2026-10-28", 4, True, tmp_path, settings=None, transport=transport_with(ideas))
    rows = run.read_registry(tmp_path / "registry.jsonl")
    assert [r["status"] for r in rows] == ["REJECTED_INVALID", "IS_FAIL", "OOS_RESERVED", "FORWARD_PENDING"]
    reserved, passed = rows[-2], rows[-1]
    assert reserved["hash"] == passed["hash"] and "is" not in reserved and "oos" not in reserved
    assert passed["attempt"] == 2 and passed["alpha"] == pytest.approx(execute.alpha_at(2)) and passed["oos_pass"]
    assert calls == [(1.0, execute.IS_WINDOW), (1.5, execute.IS_WINDOW), (1.5, execute.OOS_WINDOW)]
    assert report["forward_pending"] == ["F-20261028-02"] and "Factory: 3 ideas" in run.headline(report)
    # Same day again: nothing re-invented or re-tested.
    run.cycle("2026-10-28", 4, True, tmp_path, settings=None, transport=transport_with(ideas))
    assert len(run.read_registry(tmp_path / "registry.jsonl")) == 4 and len(calls) == 3


def test_failed_write_after_oos_never_allows_a_second_oos_run(tmp_path, monkeypatch):
    # Review R3 probe: the final record cannot be written; the rerun must not touch OOS again.
    calls = fake_results(monkeypatch, passing=(1.5,))
    real_append, writes = run.append, []

    def failing_final(path, record):
        writes.append(record.get("status"))
        if record.get("status") == "FORWARD_PENDING":
            raise OSError("injected disk failure")
        real_append(path, record)
    monkeypatch.setattr(run, "append", failing_final)
    with pytest.raises(OSError):
        run.cycle("2026-10-29", 1, True, tmp_path, None, transport_with([variant(stop_atr=1.5)]))
    monkeypatch.setattr(run, "append", real_append)
    report = run.cycle("2026-10-29", 1, True, tmp_path, None, transport_with([variant(stop_atr=1.5)]))
    assert calls.count((1.5, execute.OOS_WINDOW)) == 1
    rows = run.read_registry(tmp_path / "registry.jsonl")
    assert [r["status"] for r in rows] == ["OOS_RESERVED"]                       # day already ran
    assert [r["status"] for r in report["today"]] == ["OOS_RESERVED"]          # interrupted, visible
    assert run.counted_attempts(rows) == 1 and report["next_alpha"] == pytest.approx(execute.alpha_at(2))
    # A later day proposing the same spec is a duplicate, never a second OOS run.
    run.cycle("2026-10-30", 1, True, tmp_path, None, transport_with([variant(stop_atr=1.5)]))
    assert run.read_registry(tmp_path / "registry.jsonl")[-1]["status"] == "REJECTED_DUPLICATE"
    assert calls.count((1.5, execute.OOS_WINDOW)) == 1


def test_failed_reservation_write_runs_no_oos(tmp_path, monkeypatch):
    calls = fake_results(monkeypatch, passing=(1.5,))

    def no_disk(path, record):
        raise OSError("injected disk failure")
    monkeypatch.setattr(run, "append", no_disk)
    with pytest.raises(OSError):
        run.cycle("2026-10-29", 1, True, tmp_path, None, transport_with([variant(stop_atr=1.5)]))
    assert (1.5, execute.OOS_WINDOW) not in calls


def test_one_writer_at_a_time_however_old_the_lock(tmp_path, monkeypatch):
    # Codex release review: a live owner keeps the lock regardless of its age.
    import os
    from app.utils.session_lock import SessionLock
    calls = fake_results(monkeypatch)
    holder = SessionLock(tmp_path / "registry.lock")
    assert holder.acquire()
    try:
        os.utime(tmp_path / "registry.lock", (0, 0))                                # ancient file time
        with pytest.raises(run.FactoryBusy):
            run.cycle("2026-10-29", 1, True, tmp_path, None, transport_with([variant()]))
        assert calls == [] and run.read_registry(tmp_path / "registry.jsonl") == []
    finally:
        holder.release()
    run.cycle("2026-10-29", 1, True, tmp_path, None, transport_with([variant()]))      # owner gone
    assert len(calls) == 1
    run.cycle("2026-10-30", 1, True, tmp_path, None, transport_with([variant(stop_atr=2.0)]))
    assert len(calls) == 2                                                          # released after a run


def test_duplicates_and_family_limit_are_not_retested_and_oos_stays_hidden(tmp_path, monkeypatch):
    calls = fake_results(monkeypatch, passing=(1.5,))
    run.cycle("2026-10-27", 4, True, tmp_path, None,
              transport_with([variant(stop_atr=s) for s in (1.0, 1.5, 2.0)]))
    seen = []
    run.cycle("2026-10-28", 4, True, tmp_path, None,
              transport_with([variant(stop_atr=1.0, name="renamed"), variant(stop_atr=2.5)], seen))
    statuses = [r["status"] for r in run.read_registry(tmp_path / "registry.jsonl") if r["day"] == "2026-10-28"]
    assert statuses == ["REJECTED_DUPLICATE", "REJECTED_FAMILY_LIMIT"] and len(calls) == 4
    shown = json.dumps(seen[0])
    assert "already_tested" in seen[0] and "PASSED in-sample" in shown and "oos" not in shown.lower()


def test_ideas_that_cannot_reach_60_trades_do_not_raise_the_bar(tmp_path, monkeypatch):
    calls = fake_results(monkeypatch, passing=(1.5,))
    real = execute.evaluate
    monkeypatch.setattr(execute, "evaluate", lambda spec, window: (
        {**real(spec, window), "n": 3} if spec["stop_atr"] == 1.0 else real(spec, window)))
    seen = []
    report = run.cycle("2026-10-28", 4, True, tmp_path, None,
                       transport_with([variant(stop_atr=1.0), variant(stop_atr=1.5, vehicle="ITM")], seen))
    rows = run.read_registry(tmp_path / "registry.jsonl")
    assert [r["status"] for r in rows] == ["IS_TOO_FEW_TRADES", "OOS_RESERVED", "FORWARD_PENDING"]
    assert rows[2]["attempt"] == 1 and report["counted_attempts"] == 1
    assert report["next_alpha"] == pytest.approx(execute.alpha_at(2))
    assert len(calls) == 3 and seen[0]["feature_percentiles"]["rv_iv"]["p50"] == 0.55


def test_ai_failure_falls_back_to_the_grammar_without_leaking_details(tmp_path, monkeypatch):
    fake_results(monkeypatch)

    def broken(system, user, ai):
        raise RuntimeError("secret-looking provider text")
    report = run.cycle("2026-10-28", 3, True, tmp_path, None, transport=broken)
    rows = run.read_registry(tmp_path / "registry.jsonl")
    assert len(rows) == 3 and {r["source"] for r in rows} == {"grammar"}
    assert report["note"] == "AI failed: RuntimeError"
    for raw in run.grammar_invent(20, "seed"):
        sp.validate(raw)                                                    # sampler stays in the language


def test_codex_adds_a_second_batch_with_the_same_brief_and_gates(tmp_path, monkeypatch):
    calls = fake_results(monkeypatch)
    prompts = []

    def codex(prompt, schema):
        prompts.append(prompt)
        assert schema == run._schema()
        return {"strategies": [variant(stop_atr=2.0), variant(stop_atr=1.0, name="same as AI"),
                               variant(conditions=[{"feature": "tomorrow", "op": ">", "value": 1}])]}
    report = run.cycle("2026-10-28", 4, True, tmp_path, None, transport_with([variant(stop_atr=1.0)]),
                       codex_count=3, codex_transport=codex)
    rows = run.read_registry(tmp_path / "registry.jsonl")
    assert [(r["source"], r["status"]) for r in rows] == [
        ("codex", "REJECTED_INVALID"), ("ai", "IS_FAIL"), ("codex", "IS_FAIL"), ("codex", "REJECTED_DUPLICATE")]
    assert [r["attempt"] for r in rows if "attempt" in r] == [1, 2] and len(calls) == 2
    assert "already_tested" in prompts[0] and "do not read or run anything" in prompts[0]
    assert report["note"] is None


def test_codex_failure_keeps_ai_ideas_and_both_failing_falls_back(tmp_path, monkeypatch):
    fake_results(monkeypatch)

    def broken(prompt, schema):
        raise RuntimeError("secret-looking codex text")
    report = run.cycle("2026-10-28", 2, True, tmp_path, None, transport_with([variant()]),
                       codex_count=2, codex_transport=broken)
    assert {r["source"] for r in run.read_registry(tmp_path / "registry.jsonl")} == {"ai"}
    assert report["note"] == "Codex failed: RuntimeError"
    report = run.cycle("2026-10-29", 2, False, tmp_path, None, codex_count=2, codex_transport=broken)
    assert {r["source"] for r in run.read_registry(tmp_path / "registry.jsonl") if r["day"] == "2026-10-29"} == {
        "grammar"}
    assert report["note"] == "AI not requested; Codex failed: RuntimeError"


def test_main_runs_two_codex_ideas_unless_disabled(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(run, "cycle", lambda *a, **k: seen.append(k["codex_count"]) or {
        "today": [], "total_tested": 0, "is_passed": 0, "forward_pending": []})
    run.main(["--day", "2026-10-28", "--no-ai", "--out-dir", str(tmp_path)])
    run.main(["--day", "2026-10-28", "--no-ai", "--no-codex", "--out-dir", str(tmp_path)])
    assert seen == [2, 0]


def test_main_reports_failure_without_a_traceback(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(run, "cycle", lambda *a, **k: (_ for _ in ()).throw(OSError("disk")))
    assert run.main(["--day", "2026-10-28", "--no-ai", "--out-dir", str(tmp_path)]) == 2
    assert capsys.readouterr().out.startswith("Factory failed: OSError")
