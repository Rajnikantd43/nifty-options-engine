"""28 Oct 2026 learning loop: rules are learned only from earlier trades and judged on
later ones. Synthetic ledgers: no dependence on this machine's history or sessions."""
import csv
import json
import os
import random
from datetime import date, datetime, timedelta

import pytest

from research import learning_loop as ll

HEADER = ["day", "opened", "direction", "regime", "confidence", "dte", "bull", "bear", "net"]


@pytest.fixture(autouse=True)
def fast_bootstrap(monkeypatch):
    monkeypatch.setattr(ll, "REPS", 300)


def weekdays(start, count):
    day, out = start, []
    while len(out) < count:
        if day.weekday() < 5:
            out.append(day)
        day += timedelta(days=1)
    return out


def write_history(folder, edge, seed=7, sessions=300, oos_net=None):
    """Two trades a session. With `edge`, late trades lose and early ones win."""
    rnd = random.Random(seed)
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "baseline_20261013.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(HEADER)
        for day in weekdays(date(2024, 10, 1), sessions):
            for clock in ("10:30", "14:00"):
                if edge:
                    net = (rnd.gauss(600, 300) if clock == "10:30" else rnd.gauss(-900, 300))
                else:
                    net = rnd.gauss(-300, 1500)
                writer.writerow([day.isoformat(), clock, "PUT", "TRENDING_DOWN", "HIGH", 3, 0, 8, round(net, 2)])
        if oos_net is not None:                    # locked window: must never be read
            writer.writerow(["2026-03-02", "10:30", "PUT", "TRENDING_DOWN", "HIGH", 3, 0, 8, oos_net])


TRADE_COLUMNS = ["position_id", "direction", "opened_at", "closed_at", "expiry", "confidence", "exit_reason",
                 "exit_premium", "partial_pnl", "realised_pnl", "charges", "total_pnl"]


def closed_position(i, day, pnl):
    """The engine's final journal record for trade i (realised + partial - charges = total)."""
    return {"position_id": f"p{i}", "is_open": False, "closed_at": f"{day}T15:00:00.123456+05:30",
            "exit_reason": "STOP_LOSS", "exit_premium": 150.0, "partial_pnl": 0.0,
            "realised_pnl": float(pnl) + 10.0, "charges": 10.0}


def write_journal(folder, positions):
    with (folder / "position_state.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["position_id", "state_json"])
        for p in positions:
            writer.writerow([p["position_id"], json.dumps({"version": 1, "position": p})])


def write_marker(data, day, **fields):
    marker = {"state": "UNRESOLVED", "started_at": f"{day}T09:05:00+05:30", "exposure_unresolved": False,
              "open_position_id": None, "unresolved_transitions": [], **fields}
    (data / f"safety_session.unclean-{day}-1.json").write_text(json.dumps(marker), encoding="utf-8")


def write_session(data, day, trades, final=True, signal=True):
    """A recorded session; `final` adds a CLOSED, drained run manifest and a verified end.
    Every trade has its open and closed journal records, as the engine writes them."""
    folder = data / day
    folder.mkdir(parents=True, exist_ok=True)
    if final:
        (data / "runs").mkdir(exist_ok=True)
        (data / "runs" / f"run-{day}.json").write_text(json.dumps(
            {"day": day, "state": "CLOSED", "started_at": f"{day}T09:05:00+05:30",
             "shadow_state": "DRAINED", "orderflow_state": "DRAINED", "cleanup": {"journal": "DRAINED"}}),
            encoding="utf-8")
        with (folder / "system_events.csv").open("w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            writer.writerow(["timestamp", "event"])
            writer.writerow([f"{day}T15:40:00+05:30", "session ended"])
    with (folder / "paper_trades.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(TRADE_COLUMNS)
        for i, (clock, pnl) in enumerate(trades):
            opened = f"{day}T{clock}:02+05:30"
            writer.writerow([f"p{i}", "PUT", opened, "", "2026-11-03", "HIGH", "", "", 0, 0, 0, "-29"])  # open row
            writer.writerow([f"p{i}", "PUT", opened, f"{day}T15:00:00+05:30", "2026-11-03", "HIGH", "STOP_LOSS",
                             150, 0, round(float(pnl) + 10, 2), 10, pnl])
    write_journal(folder, [{"position_id": f"p{i}", "is_open": True} for i in range(len(trades))]
                  + [closed_position(i, day, pnl) for i, (_, pnl) in enumerate(trades)])
    with (folder / "signals.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["timestamp", "regime", "bullish_score", "bearish_score"])
        for clock, _ in trades if signal else ():
            writer.writerow([f"{day}T{clock}:02+05:30", "TRENDING_DOWN", "0", "8"])


def at(stamp):
    return datetime.fromisoformat(stamp)


def test_no_edge_is_reported_honestly_and_writes_a_rule_once_per_day(tmp_path):
    write_history(tmp_path / "hist", edge=False)
    out = tmp_path / "out"
    report = ll.run("2026-10-28", tmp_path / "data", out, tmp_path / "hist")
    assert report["status"] == "NO_EDGE_FOUND" and report["walk_forward"]["all"]["mean_R"] < 0
    ll.run("2026-10-28", tmp_path / "data", out, tmp_path / "hist")
    assert len(ll.load_filters(out / "filters.jsonl")) == 1                     # write-once per day
    assert json.loads((out / "latest.json").read_text())["status"] == "NO_EDGE_FOUND"
    assert "NO_EDGE_FOUND" in (out / "2026-10-28.md").read_text()


def test_a_real_edge_passes_walk_forward_then_needs_forward_trades(tmp_path):
    write_history(tmp_path / "hist", edge=True)
    data, out, jobs = tmp_path / "data", tmp_path / "out", tmp_path / "jobs"
    report = ll.run("2026-10-08", data, out, tmp_path / "hist", jobs, now=at("2026-10-08T20:00:00+05:30"))
    assert ["tod", "13:30+"] in report["current_rule"]
    assert report["status"] == "WALK_FORWARD_PASS_AWAITING_FORWARD"
    assert report["walk_forward"]["kept"]["mean_R"] > 0 and report["forward"]["scored"] == 0
    # Paper trades opened after 8 Oct 20:00 score the rule created then, never a later one.
    for day in weekdays(date(2026, 10, 9), 12):
        write_session(data, day.isoformat(), [("10:30", 700), ("10:45", 500), ("14:00", -900)])
    report = ll.run("2026-10-26", data, out, tmp_path / "hist", jobs, now=at("2026-10-26T20:00:00+05:30"))
    fwd = report["forward"]
    assert fwd["scored"] == 36 and fwd["skipped"]["n"] == 12 and fwd["kept"]["n"] == 24
    assert fwd["rules_used"] == {"2026-10-08": 36} and report["status"] == "PROMOTE_READY"


def test_forward_scoring_uses_only_rules_created_before_the_trade_opened(tmp_path):
    paper = [ll.trade("2026-10-28", "14:00", "PUT", "TRENDING_DOWN", "HIGH", 6, 0, 8, -900, "paper",
                      opened_at="2026-10-28T14:00:02+05:30")]
    same_day = [{"version": "2026-10-28", "created_at": "2026-10-28T23:00:00+05:30", "skips": [["tod", "13:30+"]]}]
    assert ll.forward(paper, same_day)["scored"] == 0
    earlier = [{"version": "2026-10-27", "created_at": "2026-10-27T23:00:00+05:30", "skips": [["tod", "13:30+"]]}]
    assert ll.forward(paper, earlier + same_day)["skipped"]["n"] == 1
    # Review R2 probe: a rule labelled 27 Oct but created on 29 Oct must not score a 28 Oct trade.
    backdated = [{"version": "2026-10-27", "created_at": "2026-10-29T20:00:00+05:30", "skips": []}]
    assert ll.forward(paper, backdated)["scored"] == 0
    # Out-of-order appends: the newest rule by creation time is used, not the last line.
    late, early = ({"version": v, "created_at": c, "skips": s} for v, c, s in (
        ("2026-10-27", "2026-10-27T23:00:00+05:30", []),
        ("2026-10-26", "2026-10-26T23:00:00+05:30", [["tod", "13:30+"]])))
    assert ll.forward(paper, [late, early])["kept"]["n"] == 1
    assert ll.forward(paper, [{"version": "x", "skips": []}])["scored"] == 0          # no time, no score
    assert ll.forward([{**paper[0], "opened_at": None}], earlier)["scored"] == 0


def test_backdated_run_cannot_score_trades_that_opened_before_it_ran(tmp_path):
    write_history(tmp_path / "hist", edge=True)
    data, out, jobs = tmp_path / "data", tmp_path / "out", tmp_path / "jobs"
    for day in weekdays(date(2026, 10, 9), 5):
        write_session(data, day.isoformat(), [("10:30", 700), ("14:00", -900)])
    ll.run("2026-10-08", data, out, tmp_path / "hist", jobs, now=at("2026-10-30T20:00:00+05:30"))
    report = ll.run("2026-10-30", data, out, tmp_path / "hist", jobs, now=at("2026-10-30T21:00:00+05:30"))
    assert report["forward"]["scored"] == 0


def test_v2_admits_verified_trades_from_faulted_sessions_and_keeps_the_strict_reasons(tmp_path):
    """5 Nov: v1 whole-session reasons no longer exclude; they are reported as admitted and the
    trades are marked non-strict. Protocol start and a missing opening signal still exclude."""
    data, jobs = tmp_path / "data", tmp_path / "jobs"
    write_session(data, "2026-09-28", [("10:30", 100)])                   # September fixture era
    write_session(data, "2026-10-20", [("10:30", 100)], final=False)      # no run manifest
    write_session(data, "2026-10-21", [("10:30", 100)])                   # strict evidence failed
    write_session(data, "2026-10-22", [("10:30", 100)], signal=False)     # no opening signal row
    write_session(data, "2026-10-23", [("10:30", 100)])                   # clean
    jobs.mkdir()
    (jobs / "2026-10-21.json").write_text(json.dumps({"day": "2026-10-21", "state": "FAILED"}), encoding="utf-8")
    excluded, admitted = [], []
    trades = ll.paper_trades(data, "2026-10-29", jobs, excluded, admitted)
    assert [(t["day"], t["strict"]) for t in trades] == [
        ("2026-10-20", False), ("2026-10-21", False), ("2026-10-23", True)]
    assert trades[-1]["opened_at"].startswith("2026-10-23T10:30")
    reasons = {e["day"]: e["reasons"] for e in excluded}
    assert reasons == {"2026-09-28": ["BEFORE_PROTOCOL_START"], "2026-10-22": ["NO_ENTRY_SIGNAL_ROW"]}
    strict = {a["day"]: a["strict_reasons"] for a in admitted}
    assert "NO_RUN_MANIFEST" in strict["2026-10-20"] and "FINAL_SESSION_END_UNVERIFIED" in strict["2026-10-20"]
    assert strict["2026-10-21"] == ["STRICT_EVIDENCE_FAILED"] and set(strict) == {"2026-10-20", "2026-10-21"}


def test_an_incomplete_cleanup_session_is_admitted_reported_and_absent_from_strict(tmp_path):
    data, out, jobs = tmp_path / "data", tmp_path / "out", tmp_path / "jobs"
    write_history(tmp_path / "hist", edge=False, sessions=20)
    write_session(data, "2026-10-29", [("10:30", 100)])
    manifest = data / "runs" / "run-2026-10-29.json"
    record = json.loads(manifest.read_text(encoding="utf-8"))
    manifest.write_text(json.dumps({**record, "cleanup": {"live_safety": "INCOMPLETE"}}), encoding="utf-8")
    write_marker(data, "2026-10-29", reasons=["EXTERNAL_FAULTED"])          # flat: exposure resolved
    report = ll.run("2026-10-29", data, out, tmp_path / "hist", jobs, now=at("2026-10-29T20:00:00+05:30"))
    assert report["paper_trades"] == 1 and report["excluded_paper"] == []
    assert report["admitted_despite_faults"] == [
        {"day": "2026-10-29", "trades": 1, "strict_reasons": ["CLEANUP_LIVE_SAFETY_INCOMPLETE"]}]
    assert report["strict_v1"]["paper_trades"] == 0 and report["strict_v1"]["eligibility"] == ll.STRICT_ELIGIBILITY
    text = (out / "2026-10-29.md").read_text(encoding="utf-8")
    assert "CLEANUP_LIVE_SAFETY_INCOMPLETE" in text and "Strict comparison" in text
    assert ll.load_filters(out / "filters.jsonl")[0]["eligibility"] == ll.ELIGIBILITY == "paper-eligibility-v2-2026-11-05"


def test_unresolved_exposure_or_an_open_journal_position_still_excludes_the_session(tmp_path):
    data, jobs = tmp_path / "data", tmp_path / "jobs"
    write_session(data, "2026-10-27", [("10:30", 100)])
    write_marker(data, "2026-10-27", exposure_unresolved=True)
    write_session(data, "2026-10-28", [("10:30", 100)])
    write_marker(data, "2026-10-28", unresolved_transitions=[{"position_id": "p0"}])
    write_session(data, "2026-10-29", [("10:30", 100)])
    write_marker(data, "2026-10-29", open_position_id="p9")
    write_session(data, "2026-10-30", [("10:30", 100)])
    write_journal(data / "2026-10-30", [closed_position(0, "2026-10-30", 100), {"position_id": "p9", "is_open": True}])
    excluded = []
    assert ll.paper_trades(data, "2026-10-31", jobs, excluded) == []
    assert {e["day"]: e["reasons"] for e in excluded} == {
        "2026-10-27": ["EXPOSURE_UNRESOLVED"], "2026-10-28": ["EXPOSURE_UNRESOLVED"],
        "2026-10-29": ["EXPOSURE_UNRESOLVED"], "2026-10-30": ["JOURNAL_POSITION_OPEN_AT_END"]}


def test_a_marker_must_affirm_resolved_exposure(tmp_path):
    """Codex 5 Nov: an ARMED marker or an UNRESOLVED marker without exposure_unresolved=false is unknown."""
    data, jobs = tmp_path / "data", tmp_path / "jobs"
    write_session(data, "2026-10-27", [("10:30", 100)])
    (data / "safety_session.unclean-2026-10-27-1.json").write_text(json.dumps(
        {"state": "ARMED", "started_at": "2026-10-27T09:05:00+05:30"}), encoding="utf-8")
    write_session(data, "2026-10-28", [("10:30", 100)])
    (data / "safety_session.unclean-2026-10-28-1.json").write_text(json.dumps(
        {"state": "UNRESOLVED", "started_at": "2026-10-28T09:05:00+05:30", "reasons": ["OUTBOX_FAULTED"]}),
        encoding="utf-8")
    write_session(data, "2026-10-29", [("10:30", 100)])
    write_marker(data, "2026-10-29", reasons=["OUTBOX_FAULTED"])           # affirms exposure_unresolved=false
    write_session(data, "2026-10-30", [("10:30", 100)])
    (data / "safety_session.json").write_text(json.dumps(
        {"state": "CLEAN", "started_at": "2026-10-30T09:05:00+05:30"}), encoding="utf-8")
    excluded = []
    trades = ll.paper_trades(data, "2026-10-31", jobs, excluded)
    assert [t["day"] for t in trades] == ["2026-10-29", "2026-10-30"]
    assert {e["day"]: e["reasons"] for e in excluded} == {
        "2026-10-27": ["EXPOSURE_UNCONFIRMED"], "2026-10-28": ["EXPOSURE_UNCONFIRMED"]}


def test_an_unreadable_marker_leaves_exposure_unconfirmed(tmp_path, monkeypatch):
    """Codex 5 Nov: malformed JSON or a locked marker must not be skipped silently."""
    data, jobs = tmp_path / "data", tmp_path / "jobs"
    write_session(data, "2026-10-28", [("10:30", 100)])
    (data / "safety_session.unclean-2026-10-28-1.json").write_text("{broken", encoding="utf-8")
    write_session(data, "2026-10-29", [("10:30", 100)])
    locked = data / "safety_session.unclean-2026-10-29-1.json"
    locked.write_text("{}", encoding="utf-8")
    real_read = type(locked).read_text

    def read_text(self, *a, **k):
        if self.name == locked.name:
            raise PermissionError("locked")
        return real_read(self, *a, **k)
    monkeypatch.setattr(type(locked), "read_text", read_text)
    excluded = []
    assert ll.paper_trades(data, "2026-10-31", jobs, excluded) == []
    assert {e["day"]: e["reasons"] for e in excluded} == {
        "2026-10-28": ["EXPOSURE_UNCONFIRMED"], "2026-10-29": ["EXPOSURE_UNCONFIRMED"]}


def test_an_unreadable_current_marker_counts_for_the_day_it_was_last_written(tmp_path):
    current = tmp_path / "safety_session.json"
    current.write_text("[1, 2", encoding="utf-8")
    written = datetime(2026, 11, 5, 15, 40).timestamp()
    os.utime(current, (written, written))
    assert ll.markers(tmp_path, "2026-11-05") == [{"state": "UNREADABLE"}]
    assert ll.markers(tmp_path, "2026-11-04") == []


def test_an_unreadable_journal_record_excludes_the_whole_session(tmp_path):
    """Codex 5 Nov: a verified close must not be admitted while another position's exposure is unknown."""
    data, jobs, day = tmp_path / "data", tmp_path / "jobs", "2026-10-29"
    write_session(data, day, [("10:30", 100)])
    with (data / day / "position_state.csv").open("a", newline="", encoding="utf-8") as handle:
        csv.writer(handle).writerow(["p9", "{not json"])
    excluded = []
    assert ll.paper_trades(data, day, jobs, excluded) == []
    assert excluded == [{"day": day, "trades": 1, "reasons": ["JOURNAL_RECORD_UNREADABLE"]}]
    for shape in ([], "text", 7, None):                    # Codex 5 Nov: valid JSON, wrong shape
        write_journal(data / day, [closed_position(0, day, 100)])
        with (data / day / "position_state.csv").open("a", newline="", encoding="utf-8") as handle:
            csv.writer(handle).writerow(["p9", json.dumps({"version": 1, "position": shape})])
        excluded = []
        assert ll.paper_trades(data, day, jobs, excluded) == []
        assert excluded == [{"day": day, "trades": 1, "reasons": ["JOURNAL_RECORD_UNREADABLE"]}]


def test_each_trade_must_match_its_closed_journal_record_and_add_up(tmp_path):
    data, jobs, day = tmp_path / "data", tmp_path / "jobs", "2026-10-29"
    write_session(data, day, [("10:00", 100), ("10:30", 200), ("11:00", 300), ("11:30", 400), ("12:00", 500)])
    bad_price = {**closed_position(1, day, 200), "exit_premium": 151.0}
    still_open = {**closed_position(2, day, 300), "closed_at": None}
    write_journal(data / day, [closed_position(0, day, 100), bad_price, still_open, closed_position(4, day, 500)])
    rows = list(csv.DictReader((data / day / "paper_trades.csv").open(encoding="utf-8")))
    rows[-1]["total_pnl"] = "777"                                           # p4: P&L does not add up
    with (data / day / "paper_trades.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, TRADE_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    excluded = []
    trades = ll.paper_trades(data, day, jobs, excluded)
    assert [t["R"] for t in trades] == [pytest.approx(100 / 2000)]
    assert {e["position_id"]: e["reasons"] for e in excluded} == {
        "p1": ["JOURNAL_MISMATCH"], "p2": ["JOURNAL_NOT_CLOSED"], "p3": ["JOURNAL_RECORD_MISSING"],
        "p4": ["PNL_DOES_NOT_ADD_UP"]}


def test_early_format_without_modelled_charges_is_not_mixed_with_net_trades(tmp_path):
    position = closed_position(0, "2026-10-08", -97.5)
    row = {"closed_at": "2026-10-08T15:00:00+05:30", "exit_reason": "STOP_LOSS", "exit_premium": "150",
           "partial_pnl": "0", "realised_pnl": "-87.5", "total_pnl": "-97.5"}
    assert ll.verify(row, {**position, "charges": None}) == ["NO_COST_MODEL"]
    assert ll.verify(row, position) == ["NO_COST_MODEL"]                    # row has no charges column
    assert ll.verify({**row, "charges": "10"}, position) == []
    assert ll.verify({**row, "charges": "10"}, None) == ["JOURNAL_RECORD_MISSING"]


def test_the_current_marker_counts_only_for_its_own_session(tmp_path):
    data = tmp_path
    (data / "safety_session.json").write_text(json.dumps(
        {"started_at": "2026-11-05T09:05:00+05:30", "exposure_unresolved": True}), encoding="utf-8")
    write_marker(data, "2026-11-04", reasons=["OUTBOX_FAULTED"])
    assert [m.get("exposure_unresolved") for m in ll.markers(data, "2026-11-05")] == [True]
    assert [m["reasons"] for m in ll.markers(data, "2026-11-04")] == [["OUTBOX_FAULTED"]]
    assert ll.markers(data, "2026-11-03") == []


def test_strict_comparison_scores_only_trades_from_clean_sessions(tmp_path):
    write_history(tmp_path / "hist", edge=True)
    data, out, jobs = tmp_path / "data", tmp_path / "out", tmp_path / "jobs"
    ll.run("2026-10-08", data, out, tmp_path / "hist", jobs, now=at("2026-10-08T20:00:00+05:30"))
    jobs.mkdir()
    for day in weekdays(date(2026, 10, 9), 4):
        write_session(data, day.isoformat(), [("10:30", 700), ("14:00", -900)])
    (jobs / "2026-10-09.json").write_text(json.dumps({"state": "FAILED"}), encoding="utf-8")
    report = ll.run("2026-10-20", data, out, tmp_path / "hist", jobs, now=at("2026-10-20T20:00:00+05:30"))
    assert report["forward"]["scored"] == 8 and report["strict_v1"]["forward"]["scored"] == 6
    assert report["paper_trades"] == 8 and report["strict_v1"]["paper_trades"] == 6


def test_locked_oos_history_is_never_read(tmp_path):
    write_history(tmp_path / "hist", edge=False, sessions=20, oos_net=99999)
    trades = ll.history_trades(tmp_path / "hist")
    assert trades and max(t["day"] for t in trades) <= ll.IS_END and all(t["R"] < 40 for t in trades)


def test_paper_trades_use_the_closed_row_and_the_opening_signal(tmp_path):
    write_session(tmp_path, "2026-10-28", [("09:30", -1552.28)])
    write_session(tmp_path, "2026-10-29", [("10:00", 100)])
    (t,) = ll.paper_trades(tmp_path, "2026-10-28", tmp_path / "jobs")         # later day excluded
    assert t["R"] == pytest.approx(-1552.28 / 2000) and t["margin"] == "7+" and t["regime"] == "TRENDING_DOWN"
    assert t["dteb"] == "4+" and t["tod"] == "09:15-10:00" and t["weekday"] == "Wed" and t["align"] == "with"


def test_main_reports_failure_without_a_traceback(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(ll, "run", lambda *a, **k: (_ for _ in ()).throw(OSError("disk")))
    assert ll.main(["--day", "2026-10-28", "--out-dir", str(tmp_path)]) == 2
    assert capsys.readouterr().out.startswith("Learning loop failed: OSError")
