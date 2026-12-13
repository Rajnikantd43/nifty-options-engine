"""VX1-F forward logging: real-time only, frozen definition, blind until evaluation."""

import json
import math
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from app.market_data.models import Candle
from app.utils.time_utils import IST
from research.decision import vx1_forward as vf

DAY = datetime(2026, 10, 21, tzinfo=IST)             # first forward session (Wednesday)


def candles(day, closes, start="09:15"):
    t = datetime.combine(day.date(), datetime.strptime(start, "%H:%M").time(), IST)
    out = []
    for c in closes:
        out.append(Candle("NSE_INDEX|Nifty 50", t, 5, c, c + 1, c - 1, c, closed=True))
        t += timedelta(minutes=5)
    return out


def inputs_at(now, closes, vix=14.0, vix_age=5.0):
    return SimpleNamespace(now=now, closed_candles=candles(now, closes), vix=vix, spot=closes[-1],
                           option_chain=None, health=SimpleNamespace(vix_age_seconds=vix_age))


def settings(tmp_path):
    (tmp_path / DAY.date().isoformat()).mkdir(exist_ok=True)
    (tmp_path / DAY.date().isoformat() / "decision_inputs.csv").write_text("timestamp\n", encoding="utf-8")
    return SimpleNamespace(storage=SimpleNamespace(data_path=lambda: tmp_path))


def records(out):
    return {r["slot"]: r for r in vf._read(out / "forecasts.jsonl")}


def test_feature_matches_the_vx1_definition_and_frozen_cut_points():
    closes = [23000 + (5 if i % 2 else -5) for i in range(14)]      # 09:15 .. 10:20
    now = DAY.replace(hour=10, minute=20, second=20)
    fields, why = vf.compute(inputs_at(now, closes), "10:15", 65, None)
    assert why is None
    window = closes[:13]                                             # 09:15 .. 10:15: 13 bars, 12 returns
    rets = [math.log(b / a) for a, b in zip(window, window[1:])]
    rv = math.sqrt(sum(r * r for r in rets) / 12)
    iv = 14.0 / 100 / math.sqrt(252 * 75)
    assert fields["x"] == pytest.approx(rv / iv) and fields["tercile"] == vf.tercile(rv / iv)
    assert fields["p_move_ge_9"] == vf.BASE_RATE_9[fields["tercile"]]
    assert fields["due_at"] == DAY.replace(hour=11, minute=20).isoformat()
    assert [c for _, c in fields["window"]] == window                 # inputs persisted with the record
    assert vf.tercile(0.401) == 0 and vf.tercile(0.402) == 1 and vf.tercile(0.576) == 2


def test_missing_inputs_abstain_with_a_reason():
    now = DAY.replace(hour=10, minute=20, second=20)
    closes = [23000.0] * 14
    assert vf.compute(inputs_at(now, closes, vix=None), "10:15", 65, None) == (None, "VIX_MISSING")
    assert vf.compute(inputs_at(now, closes[:10]), "10:15", 65, None)[1] == "BAR_NOT_IN_SNAPSHOT"
    late = now + timedelta(minutes=10)
    assert vf.compute(inputs_at(late, closes), "10:15", 65, None)[1].startswith("SNAPSHOT_LAG")


@pytest.mark.parametrize("vix,age,reason", [(float("inf"), 5.0, "VIX_INVALID"), (float("nan"), 5.0, "VIX_INVALID"),
                                            (-1.0, 5.0, "VIX_INVALID"), (14.0, 301.0, "VIX_STALE_OR_AGE_UNKNOWN"),
                                            (14.0, float("inf"), "VIX_STALE_OR_AGE_UNKNOWN"),
                                            (14.0, -1.0, "VIX_STALE_OR_AGE_UNKNOWN")])
def test_compute_rejects_nonfinite_or_stale_vix(vix, age, reason):
    """CM04: VIX must be finite, positive and no older than the engine's own 300 s budget."""
    now = DAY.replace(hour=10, minute=20, second=20)
    assert vf.compute(inputs_at(now, [23000.0 + i for i in range(14)], vix, age), "10:15", 65, None) == (None, reason)


def test_compute_rejects_nonfinite_or_unclosed_bars():
    now = DAY.replace(hour=10, minute=20, second=20)
    inp = inputs_at(now, [23000.0 + i for i in range(14)])
    inp.closed_candles[5] = Candle("NSE_INDEX|Nifty 50", inp.closed_candles[5].start, 5, 1, 1, 1, float("nan"),
                                   closed=True)
    assert vf.compute(inp, "10:15", 65, None) == (None, "BAR_INVALID")
    inp = inputs_at(now, [23000.0 + i for i in range(14)])
    bad = inp.closed_candles[3]
    inp.closed_candles[3] = Candle("NSE_INDEX|Nifty Bank", bad.start, 5, 1, 1, 1, 1, closed=True)
    assert vf.compute(inp, "10:15", 65, None) == (None, "BAR_INVALID")


def test_step_forecasts_in_real_time_never_backfills_and_refuses_exposed_days(tmp_path):
    out = tmp_path / "vx1"
    vf.freeze(out)
    s = settings(tmp_path)
    closes = [23000 + i for i in range(14)]
    snap = {"value": (None, "NO_RECORDED_CYCLE")}
    fn = lambda settings, day, now: snap["value"]                     # noqa: E731
    now = DAY.replace(hour=10, minute=20, second=10)
    assert vf.step(s, now, out, fn) == 0                               # engine has not written 10:15 yet
    snap["value"] = ((inputs_at(now, closes), 65, "sid1"), None)
    assert vf.step(s, now + timedelta(seconds=20), out, fn) == 1
    assert vf.step(s, now + timedelta(seconds=40), out, fn) == 0       # one record per bar
    (rec,) = vf._read(out / "forecasts.jsonl")
    assert rec["status"] == "FORECAST" and rec["slot"] == "10:15" and rec["observational"] is True
    assert rec["code_sha"] == vf.CODE_SHA and rec["created_at"] < rec["due_at"]
    assert rec["manifest_digest"] == vf.load_manifest(out)["digest"] and vf.admit(rec, rec["manifest_digest"]) is None
    # The laptop slept 10:22-10:40: those bars are missed, not forecast after the fact.
    later = DAY.replace(hour=10, minute=40, second=5)
    snap["value"] = ((inputs_at(later, [23000 + i for i in range(18)]), 65, "sid2"), None)
    vf.step(s, later, out, fn)
    recs = records(out)
    assert [recs[k]["reason"] for k in ("10:20", "10:25", "10:30")] == ["MISSED_REALTIME_WINDOW"] * 3
    assert recs["10:35"]["status"] == "FORECAST"
    exposed = DAY.replace(day=20, hour=11)
    assert vf.step(s, exposed, out, fn) == 0                           # before FORWARD_START: refused


def test_step_rejects_future_or_inconsistent_snapshot_time_with_a_frozen_manifest(tmp_path):
    """CM04 regression without the manifest shortcut: the snapshot as-of must not be
    later than the writing clock, and the journal row time must lie between them."""
    out, s = tmp_path / "vx", settings(tmp_path)
    vf.freeze(out)
    now = DAY.replace(hour=10, minute=20, second=5)
    future = inputs_at(now + timedelta(seconds=60), [23000. + i for i in range(14)])
    vf.step(s, now, out, lambda *a: ((future, 65, "f"), None))
    assert records(out)["10:15"] == {**records(out)["10:15"], "status": "ABSTAIN", "reason": "SNAPSHOT_FROM_FUTURE"}
    out2 = tmp_path / "vx2"
    vf.freeze(out2)
    ok = inputs_at(now, [23000. + i for i in range(14)])
    vf.step(s, now + timedelta(seconds=5), out2,
            lambda *a: ((ok, 65, "f", None, now + timedelta(minutes=5)), None))
    assert records(out2)["10:15"]["reason"] == "SNAPSHOT_ROW_TIME_INVALID"


def test_unfrozen_or_changed_manifest_writes_no_forecast(tmp_path, monkeypatch):
    s = settings(tmp_path)
    now = DAY.replace(hour=10, minute=20, second=5)
    inp = inputs_at(now, [23000. + i for i in range(14)])
    vf.step(s, now, tmp_path / "a", lambda *a: ((inp, 65, "f"), None))
    assert records(tmp_path / "a")["10:15"]["reason"] == "MANIFEST_NOT_FROZEN"
    vf.freeze(tmp_path / "b")
    monkeypatch.setattr(vf, "manifest_body", lambda: {"dependencies": "changed code"})
    vf.step(s, now, tmp_path / "b", lambda *a: ((inp, 65, "f"), None))
    assert records(tmp_path / "b")["10:15"]["reason"] == "MANIFEST_MISMATCH"


def test_frozen_manifest_is_never_replaced(tmp_path, monkeypatch):
    first = vf.freeze(tmp_path)
    assert vf.freeze(tmp_path)["digest"] == first["digest"]           # same code: idempotent
    monkeypatch.setattr(vf, "manifest_body", lambda: {"changed": True})
    with pytest.raises(vf.EvidenceCollision):
        vf.freeze(tmp_path)
    assert vf.load_manifest(tmp_path)["digest"] == first["digest"]


def test_slot_commit_is_exclusive_even_when_writers_saw_no_record(tmp_path, monkeypatch):
    """CM05: two writers that both observed an empty slot; the claim file decides."""
    out, s = tmp_path / "vx", settings(tmp_path)
    vf.freeze(out)
    now = DAY.replace(hour=10, minute=20, second=5)
    inp = inputs_at(now, [23000. + i for i in range(14)])
    monkeypatch.setattr(vf, "committed", lambda out_dir, day=None: ({}, []))
    assert vf.step(s, now, out, lambda *a: ((inp, 65, "f"), None)) == 1
    assert vf.step(s, now + timedelta(seconds=1), out, lambda *a: ((inp, 65, "f"), None)) == 0
    assert len((out / "forecasts.jsonl").read_text().splitlines()) == 1
    assert len(list((out / "records" / "2026-10-21").glob("*.json"))) == 1


def test_torn_journal_line_and_uncommitted_records_are_quarantined_not_rewritten(tmp_path):
    out, s = tmp_path / "vx", settings(tmp_path)
    vf.freeze(out)
    now = DAY.replace(hour=10, minute=20, second=5)
    vf.step(s, now, out, lambda *a: ((inputs_at(now, [23000. + i for i in range(14)]), 65, "f"), None))
    with open(out / "forecasts.jsonl", "a", encoding="utf-8") as h:
        h.write('{"status": "FORECAST", "day": "2026-10-21", "slot": "10:20"}\n{"torn": ')
    before = (out / "forecasts.jsonl").read_bytes()
    admitted, _, rejected = vf.classify(out)
    assert len(admitted) == 1
    assert sorted(r for _, r in rejected) == ["NO_COMMIT_CLAIM", "TORN_LINE"]
    vf.score(out, tmp_path / "history", now=now)
    assert (out / "forecasts.jsonl").read_bytes() == before
    assert {q["reason"] for q in vf._read(out / "quarantine.jsonl")} == {"NO_COMMIT_CLAIM", "TORN_LINE"}


# ------------------------------------------------------------------ admission, binding, evaluation
def official_history(hist, day="2026-10-21", step=2.0, staged=True):
    t = datetime.fromisoformat(f"{day}T09:15:00+05:30")
    folder = hist / ("staging/index" if staged else "index")
    folder.mkdir(parents=True, exist_ok=True)
    name = f"NIFTY_5m_{day[:7]}__20261021T100000Z.csv" if staged else f"NIFTY_5m_{day[:7]}.csv"
    with open(folder / name, "a", encoding="utf-8") as h:
        if h.tell() == 0:
            h.write("timestamp,open,high,low,close\n")
        for i in range(75):
            h.write(f"{(t + timedelta(minutes=5 * i)).isoformat()},1,1,1,{23000 + step * i}\n")


def commit_forecast(out, day="2026-10-21", slot="10:15", tercile=2, digest=None):
    start = datetime.fromisoformat(f"{day}T{slot}:00+05:30")
    decision = start + timedelta(minutes=5)
    x = {0: 0.3, 1: 0.5, 2: 0.8}[tercile]
    rec = {"protocol": vf.PROTOCOL, "implementation": vf.IMPLEMENTATION, "code_sha": vf.CODE_SHA,
           "manifest_digest": digest or vf.load_manifest(out)["digest"], "forecast_id": vf.forecast_id(day, slot),
           "day": day, "slot": slot, "created_at": (decision + timedelta(seconds=30)).isoformat(),
           "observational": True, "status": "FORECAST", "bar_start": start.isoformat(), "bar_close": 23025.0,
           "decision_at": decision.isoformat(), "as_of": (decision + timedelta(seconds=10)).isoformat(),
           "due_at": (decision + timedelta(minutes=60)).isoformat(), "rv": 0.0008, "iv_per_bar": 0.001,
           "vix": 14.0, "x": x, "tercile": tercile, "p_move_ge_9": vf.BASE_RATE_9[tercile],
           "hurdle_60m_pts": 30.0}
    assert vf.commit(out, rec)
    return dict(rec, record_hash=vf.record_hash(rec))


def test_admission_rejects_exposed_wrong_version_and_bad_horizon(tmp_path):
    out = tmp_path / "vx"
    digest = vf.freeze(out)["digest"]
    good = commit_forecast(out)
    assert vf.admit(good, digest) is None
    for change, reason in [({"day": "2026-10-20"}, "EXPOSED_DAY"), ({"protocol": "VX1-F-0"}, "WRONG_PROTOCOL"),
                           ({"manifest_digest": "x"}, "WRONG_MANIFEST"),
                           ({"due_at": "2026-10-21T11:25:00+05:30"}, "BAD_HORIZON"),
                           ({"created_at": "2026-10-21T11:21:00+05:30"}, "TIME_ORDER"),
                           ({"created_at": "2026-10-21T10:24:00+05:30"}, "NOT_REAL_TIME"),
                           ({"x": float("inf")}, "HASH_MISMATCH"),      # a non-finite value cannot be committed
                           ({"iv_per_bar": 0.0}, "BAD_VALUES"), ({"p_move_ge_9": 0.9}, "BAD_VALUES")]:
        bad = dict(good, **change)
        bad["record_hash"] = vf.record_hash(bad)
        assert vf.admit(bad, digest) == reason, change
    assert vf.admit(dict(good, x=0.81), digest) == "HASH_MISMATCH"   # edited after commit


def test_binding_waits_for_maturity_and_complete_bars_and_stores_no_outcome(tmp_path):
    out, hist = tmp_path / "vx", tmp_path / "history"
    vf.freeze(out)
    commit_forecast(out)
    assert vf.score(out, hist, now=DAY.replace(hour=16)) == 0          # no official bars yet
    official_history(hist)
    assert vf.score(out, hist, now=DAY.replace(hour=11, minute=19)) == 0   # due 11:20: immature
    assert vf.score(out, hist, now=DAY.replace(hour=16)) == 1
    assert vf.score(out, hist, now=DAY.replace(hour=17)) == 0          # bound once
    (b,) = vf._read(out / "bindings.jsonl")
    assert not {"hit_9", "brier_9", "move", "official_close", "y"} & set(b)          # blind
    snap = json.loads((out / "outcomes" / "2026-10-21.json").read_text())
    assert len(snap["closes"]) == 75 and b["outcome_sha256"] == vf.sha256_file(out / "outcomes" / "2026-10-21.json")
    st = vf.status(out, hist)
    assert st["forecasts"] == 1 and st["bound"] == 1 and st["eligible_sessions"] == 0
    assert not any(k in json.dumps(st) for k in ("hit_9", "brier", "move"))   # counts only


def test_outcome_grid_must_be_exact_and_sources_must_agree(tmp_path):
    hist = tmp_path / "history"
    official_history(hist)
    assert len(vf.official_closes("2026-10-21", hist)) == 75
    official_history(hist, staged=False, step=3.0)                   # canonical disagrees
    out = tmp_path / "vx"
    assert vf.outcome_snapshot(out, "2026-10-21", hist) is None
    assert vf._read(out / "outcome_conflicts.jsonl")[0]["day"] == "2026-10-21"
    dup = tmp_path / "dup"
    official_history(dup)
    official_history(dup)                                            # 150 rows: duplicate bars
    assert vf.official_closes("2026-10-21", dup) == {}


def test_eligibility_counts_unique_bound_forward_forecasts_only(tmp_path):
    out, hist = tmp_path / "vx", tmp_path / "history"
    vf.freeze(out)
    official_history(hist)
    for slot in list(vf.slots(DAY.date()))[:23]:
        commit_forecast(out, slot=slot)
    vf.score(out, hist, now=DAY.replace(hour=16))
    with open(out / "bindings.jsonl", "a", encoding="utf-8") as h:   # duplicated bindings do not count
        h.write((open(out / "bindings.jsonl", encoding="utf-8").read().splitlines()[0] + "\n") * 5)
    assert vf.eligible_sessions(out, hist) == []                      # 23 unique < 24
    commit_forecast(out, slot=list(vf.slots(DAY.date()))[23])
    vf.score(out, hist, now=DAY.replace(hour=16))
    assert vf.eligible_sessions(out, hist) == ["2026-10-21"]


def forward_sessions(tmp_path, n=20, terciles=(2,), per_day=24):
    out, hist = tmp_path / "vx", tmp_path / "history"
    vf.freeze(out)
    days = [d for d in (DAY + timedelta(days=i) for i in range(40)) if d.weekday() < 5][:n]
    for d in days:
        day = d.date().isoformat()
        official_history(hist, day)
        for i, slot in enumerate(list(vf.slots(d.date()))[:per_day]):
            commit_forecast(out, day, slot, terciles[i % len(terciles)])
    vf.score(out, hist, now=days[-1].replace(hour=16))
    return out, hist, [d.date().isoformat() for d in days]


def test_evaluation_needs_20_sessions_and_a_named_release_and_runs_once(tmp_path):
    out, hist, days = forward_sessions(tmp_path, n=19)
    with pytest.raises(RuntimeError, match="20 required"):
        vf.evaluate(out, hist)
    out, hist, days = forward_sessions(tmp_path / "b", n=20)
    with pytest.raises(RuntimeError, match="released-by"):
        vf.evaluate(out, hist)
    assert not (out / "release.json").exists()
    result = vf.evaluate(out, hist, released_by="owner")
    assert result["verdict"] == "INCONCLUSIVE" and result["tercile_counts"][0] == 0
    assert vf._read(out / "access_ledger.jsonl")[0]["by"] == "owner"
    with pytest.raises(RuntimeError, match="once"):
        vf.evaluate(out, hist, released_by="owner")


def test_evaluation_computes_outcomes_from_the_bound_snapshots(tmp_path):
    out, hist, days = forward_sessions(tmp_path, n=20, terciles=(0, 2))
    result = vf.evaluate(out, hist, released_by="test")
    assert result["tercile_counts"] == {0: 240, 1: 0, 2: 240}
    # every 60-min move is 12 bars x 2 pts = 24 >= 9: both terciles hit 100%, no ordering
    assert result["top_minus_bottom_hit9"] == 0 and result["verdict"] == "FAIL"
