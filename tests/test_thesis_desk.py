"""Thesis desk (30 Oct 2026): the AI writes the record, code decides what happens."""
import csv
import json
from datetime import date, datetime, timedelta

import pytest

from research.thesis_desk import ai as desk_ai, evidence, score
from research.thesis_desk import desk as desk_module
from research.thesis_desk.desk import Desk, entry_check
from research.thesis_desk.record import RecordError, met, validate

DAY = date(2026, 11, 2)
LEVELS = {"VWAP": 23000.0, "EMA20": 23010.0, "DAY_HIGH": 23060.0, "DAY_LOW": 22950.0, "OR_HIGH": 23040.0,
          "OR_LOW": 22980.0, "PDH": 23100.0, "PDL": 22900.0, "PDC": 22990.0, "SWING_HIGH": 23060.0,
          "SWING_LOW": 22950.0, "SUPPORT": 23000.0, "RESISTANCE": 23050.0, "CALL_WALL": 23200.0,
          "PUT_WALL": 22800.0}


def at(clock):
    return datetime.fromisoformat(f"{DAY.isoformat()}T{clock}:00+05:30")


def bar(clock, o, h, l, c):
    return {"start": at(clock), "open": o, "high": h, "low": l, "close": c}


def record(**changes):
    base = {"thesis": "balanced above VWAP", "market_state": "BALANCING", "bias": "NEUTRAL", "playbook": "NONE",
            "supporting": [], "conflicting": [], "missing_or_stale": [], "alternative": "", "call_case": "",
            "put_case": "", "wait_case": "", "relation_to_active": "NONE", "action": "WAIT",
            "direction": "NONE", "trigger": {"bar": "CLOSE", "op": "ABOVE", "level": "NONE"},
            "invalidation": {"bar": "CLOSE", "op": "BELOW", "level": "NONE"},
            "stop_level": "NONE", "target_level": "NONE", "expiry_minutes": 30}
    return {**base, **changes}


def call_candidate(**changes):
    # Long above the opening-range high; invalid below VWAP; stop at the support, target the PDH.
    return record(**{"bias": "CALL", "direction": "CALL", "action": "PREPARE_CANDIDATE", "playbook": "BREAKOUT",
                     "trigger": {"bar": "CLOSE", "op": "ABOVE", "level": "OR_HIGH"},
                     "invalidation": {"bar": "CLOSE", "op": "BELOW", "level": "VWAP"},
                     "stop_level": "SUPPORT", "target_level": "PDH", **changes})


def put_candidate(**changes):
    return record(**{"bias": "PUT", "direction": "PUT", "action": "PREPARE_CANDIDATE", "playbook": "BREAKOUT",
                     "trigger": {"bar": "CLOSE", "op": "BELOW", "level": "OR_LOW"},
                     "invalidation": {"bar": "CLOSE", "op": "ABOVE", "level": "RESISTANCE"},
                     "stop_level": "RESISTANCE", "target_level": "PDL", **changes})


def packet(clock, last, blocked=False, levels=LEVELS, atr=25.0):
    return {"as_of": (at(clock) + timedelta(seconds=2)).isoformat(), "day": DAY.isoformat(), "spot": last["close"],
            "levels": dict(levels), "structure": {"atr": atr, "last_bar": {"start": last["start"].strftime("%H:%M")}},
            "options_economics": {"ce": {"ask": 120.0}, "pe": {"ask": 110.0}},
            "missing_or_stale": ["option chain STALE"] if blocked else [], "entry_blocked_by_data": blocked}


class Script:
    """A scripted AI author: returns the queued records in order (None = provider failure)."""

    def __init__(self, *records):
        self.queue, self.payloads = list(records), []

    def __call__(self, transport, config, payload):
        self.payloads.append(payload)
        item = self.queue.pop(0) if self.queue else record()
        if item is None:
            return None, {"latency_seconds": 0.1, "error": "APITimeoutError"}
        return validate(item), {"latency_seconds": 0.1, "error": None}


def desk(tmp_path, *records, max_calls=80):
    author = Script(*records)
    return Desk("full", tmp_path / "full", object(), None, max_calls=max_calls, author=author), author


def events(tmp_path, arm="full"):
    path = tmp_path / arm / "events.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def kinds(tmp_path):
    return [e["kind"] for e in events(tmp_path)]


# ---------------------------------------------------------------- record

def test_record_validation_fails_closed():
    assert validate(call_candidate())["direction"] == "CALL"
    with pytest.raises(RecordError):
        validate({k: v for k, v in record().items() if k != "thesis"})
    with pytest.raises(RecordError):
        validate({**record(), "price": 23000})                   # no room for an invented number
    with pytest.raises(RecordError):
        validate(call_candidate(direction="NONE"))
    with pytest.raises(RecordError):
        validate(call_candidate(bias="PUT"))
    with pytest.raises(RecordError):
        validate(call_candidate(stop_level="NONE"))
    with pytest.raises(RecordError):
        validate(record(expiry_minutes=True))
    with pytest.raises(RecordError):
        validate(call_candidate(trigger={"bar": "CLOSE", "op": "ABOVE", "level": "23040"}))


def test_conditions_use_closed_bar_fields():
    condition = {"bar": "CLOSE", "op": "ABOVE", "level": "OR_HIGH", "price": 23040.0}
    assert not met(condition, bar("10:00", 23030, 23050, 23020, 23035))      # wick above is not a close
    assert met(condition, bar("10:00", 23030, 23050, 23020, 23045))
    assert met({"bar": "LOW", "op": "BELOW", "level": "VWAP", "price": 23000.0}, bar("10:00", 23010, 23020, 22990, 23015))


def test_entry_check_enforces_costs_and_sides():
    assert "reward after cost" in entry_check("CALL", 23045, 23015, 23080, 25)
    assert entry_check("CALL", 23045, 23015, 23100, 25) is None              # risk 30, reward 55-9=46 >= 45
    assert "loss side" in entry_check("CALL", 23045, 23050, 23100, 25)
    assert "profit side" in entry_check("PUT", 22975, 23000, 23000, 25)
    assert "above 2.5 ATR" in entry_check("CALL", 23045, 22950, 23300, 25)
    assert "below 5" in entry_check("CALL", 23045, 23042, 23100, 25)


# ---------------------------------------------------------------- desk rules

def test_trigger_enters_on_a_later_closed_bar_and_target_exits(tmp_path):
    levels = {**LEVELS, "SUPPORT": 23015.0}
    d, _ = desk(tmp_path, call_candidate(), record(relation_to_active="KEEP"), record(), record())
    b1 = bar("09:55", 23020, 23035, 23015, 23030)
    assert d.step(packet("10:00", b1, levels=levels), [b1]) == "PREPARED"
    b2 = bar("10:00", 23030, 23050, 23028, 23045)                       # close above OR_HIGH 23040
    d.step(packet("10:05", b2, levels=levels), [b1, b2])
    assert "ENTRY_ACCEPTED" in kinds(tmp_path) and "ENTRY" not in kinds(tmp_path)   # decided after the close
    b3 = bar("10:05", 23044, 23048, 23038, 23046)                       # began before the 10:05:02 decision
    d.step(packet("10:10", b3, levels=levels), [b1, b2, b3])
    assert "ENTRY" not in kinds(tmp_path)
    b4 = bar("10:10", 23045, 23105, 23040, 23090)                       # first bar after the decision
    d.step(packet("10:15", b4, levels=levels), [b1, b2, b3, b4])
    entry = next(e for e in events(tmp_path) if e["kind"] == "ENTRY")
    assert entry["entry"] == 23045 and entry["stop"] == 23015 and entry["target"] == 23100
    assert entry["opened_at"].startswith(f"{DAY}T10:10") and entry["decided_at"].startswith(f"{DAY}T10:05:02")
    assert entry["option_ask_at_decision"] == 120.0
    exit_ = next(e for e in events(tmp_path) if e["kind"] == "EXIT")
    assert exit_["reason"] == "TARGET" and exit_["net_points"] == 55 - 9


def test_opposite_direction_is_rejected_until_invalidation_fires(tmp_path):
    d, _ = desk(tmp_path, call_candidate(), put_candidate(relation_to_active="REVISE"), put_candidate())
    b1 = bar("09:55", 23020, 23035, 23010, 23030)
    d.step(packet("10:00", b1), [b1])
    b2 = bar("10:00", 23030, 23035, 23005, 23010)                       # above VWAP: still valid
    assert d.step(packet("10:05", b2), [b1, b2]) == "FLIP_REJECTED"
    assert d.state["active"]["direction"] == "CALL"
    b3 = bar("10:05", 23010, 23012, 22990, 22995)                       # close below VWAP: invalidated
    assert d.step(packet("10:10", b3), [b1, b2, b3]) == "PREPARED"
    assert d.state["active"]["direction"] == "PUT"
    assert kinds(tmp_path)[:3] == ["PREPARED", "FLIP_REJECTED", "INVALIDATED"]


def test_same_bar_trigger_and_invalidation_counts_as_invalidation(tmp_path):
    cand = call_candidate(trigger={"bar": "HIGH", "op": "ABOVE", "level": "OR_HIGH"},
                          invalidation={"bar": "LOW", "op": "BELOW", "level": "VWAP"})
    d, _ = desk(tmp_path, cand)
    b1 = bar("09:55", 23020, 23030, 23010, 23025)
    d.step(packet("10:00", b1), [b1])
    b2 = bar("10:00", 23025, 23045, 22995, 23020)                       # both on one bar
    d.step(packet("10:05", b2), [b1, b2])
    assert "INVALIDATED" in kinds(tmp_path) and "ENTRY" not in kinds(tmp_path)


def test_stop_before_target_on_the_same_bar_and_frozen_levels(tmp_path):
    levels = {**LEVELS, "SUPPORT": 23015.0}
    d, _ = desk(tmp_path, call_candidate(action="PROPOSE_PAPER_ENTRY"), record())
    b1 = bar("09:55", 23030, 23046, 23028, 23045)
    assert d.step(packet("10:00", b1, levels=levels), [b1]) == "ENTRY_PROPOSED"
    moved = {**levels, "SUPPORT": 22900.0, "PDH": 23300.0}              # later packets cannot move them
    b2 = bar("10:00", 23045, 23050, 23040, 23046)
    d.step(packet("10:05", b2, levels=moved), [b1, b2])
    b3 = bar("10:05", 23045, 23110, 23010, 23050)                       # fill bar touches both
    d.step(packet("10:10", b3, levels=moved), [b1, b2, b3])
    exit_ = next(e for e in events(tmp_path) if e["kind"] == "EXIT")
    assert exit_["reason"] == "STOP" and exit_["exit"] == 23015


def test_proposal_without_a_met_trigger_is_downgraded(tmp_path):
    d, _ = desk(tmp_path, call_candidate(action="PROPOSE_PAPER_ENTRY"))
    b1 = bar("09:55", 23020, 23035, 23010, 23030)
    assert d.step(packet("10:00", b1), [b1]) == "PREPARED"
    assert "PROPOSAL_DOWNGRADED" in kinds(tmp_path) and d.state["position"] is None


def test_stale_data_late_entries_and_daily_cap_block_entries(tmp_path):
    levels = {**LEVELS, "SUPPORT": 23015.0}
    d, _ = desk(tmp_path, call_candidate(action="PROPOSE_PAPER_ENTRY"))
    b1 = bar("09:55", 23030, 23046, 23028, 23045)
    d.step(packet("10:00", b1, blocked=True, levels=levels), [b1])
    assert "data stale" in next(e for e in events(tmp_path) if e["kind"] == "ENTRY_REJECTED")["reason"]

    late = tmp_path / "late"
    d2 = Desk("full", late / "full", object(), None, author=Script(call_candidate(action="PROPOSE_PAPER_ENTRY")))
    b2 = bar("14:30", 23030, 23046, 23028, 23045)
    d2.step(packet("14:35", b2, levels=levels), [b2])
    assert "entry window" in events(late)[-1]["reason"]

    capped = tmp_path / "cap"
    d3 = Desk("full", capped / "full", object(), None, author=Script(call_candidate(action="PROPOSE_PAPER_ENTRY")))
    d3.state["entries"] = 3
    d3.step(packet("10:00", b1, levels=levels), [b1])
    assert "3 entries already" in events(capped)[-1]["reason"]


def test_a_trigger_seen_late_after_a_restart_is_not_entered(tmp_path):
    levels = {**LEVELS, "SUPPORT": 23015.0}
    d, _ = desk(tmp_path, call_candidate())
    b1 = bar("09:55", 23020, 23035, 23015, 23030)
    d.step(packet("10:00", b1, levels=levels), [b1])
    restarted = Desk("full", tmp_path / "full", object(), None, author=Script(record()))
    assert restarted.state["active"] is not None                        # state survived the restart
    b2 = bar("10:00", 23030, 23050, 23028, 23045)                       # trigger bar missed while down
    b3 = bar("10:05", 23045, 23050, 23040, 23046)
    restarted.step(packet("10:10", b3, levels=levels), [b1, b2, b3])
    rejected = next(e for e in events(tmp_path) if e["kind"] == "ENTRY_REJECTED")
    assert "seen late" in rejected["reason"] and restarted.state["position"] is None


def test_stand_down_is_always_allowed_and_failures_change_nothing(tmp_path):
    d, _ = desk(tmp_path, call_candidate(), None, record(action="WAIT"))
    b1 = bar("09:55", 23020, 23035, 23010, 23030)
    d.step(packet("10:00", b1), [b1])
    b2 = bar("10:00", 23030, 23035, 23020, 23032)
    assert d.step(packet("10:05", b2), [b1, b2]) == "AI_FAILED"
    assert d.state["active"] is not None
    b3 = bar("10:05", 23032, 23036, 23025, 23030)
    assert d.step(packet("10:10", b3), [b1, b2, b3]) == "STOOD_DOWN" and d.state["active"] is None


def test_ai_budget_is_persisted_and_enforced(tmp_path):
    d, author = desk(tmp_path, record(), record(), max_calls=1)
    b1 = bar("09:55", 23020, 23035, 23010, 23030)
    d.step(packet("10:00", b1), [b1])
    again = Desk("full", tmp_path / "full", object(), None, max_calls=1, author=author)
    b2 = bar("10:00", 23030, 23035, 23020, 23032)
    assert again.step(packet("10:05", b2), [b1, b2]) == "BUDGET_EXHAUSTED"
    assert len(author.payloads) == 1


def test_mandatory_exit_on_the_15_10_bar(tmp_path):
    levels = {**LEVELS, "SUPPORT": 23015.0}
    d, _ = desk(tmp_path, call_candidate(action="PROPOSE_PAPER_ENTRY"), record(), record())
    b1 = bar("14:20", 23030, 23046, 23028, 23045)
    d.step(packet("14:25", b1, levels=levels), [b1])
    mid = bar("14:25", 23045, 23050, 23040, 23048)
    fill = bar("14:30", 23045, 23050, 23040, 23048)
    d.step(packet("14:30", mid, levels=levels), [b1, mid])              # the fill moment (14:30:02)
    d.step(packet("14:35", fill, levels=levels), [b1, mid, fill])
    held = [bar(f"{h}:{m:02d}", 23045, 23060, 23040, 23050) for h, m in
            (("14", 35), ("14", 40), ("14", 45), ("14", 50), ("14", 55), ("15", 0))]
    b2 = bar("15:05", 23045, 23060, 23040, 23055)
    d.step(packet("15:10", b2, levels=levels), [b1, mid, fill, *held, b2])
    exit_ = next(e for e in events(tmp_path) if e["kind"] == "EXIT")
    assert exit_["reason"] == "TIME_EXIT_15_10" and exit_["exit"] == 23055


def test_discretionary_exit_narrows_risk_only(tmp_path):
    levels = {**LEVELS, "SUPPORT": 23015.0}
    d, _ = desk(tmp_path, call_candidate(action="PROPOSE_PAPER_ENTRY"), put_candidate(action="PROPOSE_PAPER_ENTRY"),
                record(action="INVALIDATE_CANDIDATE"))
    b1 = bar("10:00", 23030, 23046, 23028, 23045)
    d.step(packet("10:05", b1, levels=levels), [b1])
    b2 = bar("10:05", 23045, 23050, 23030, 23040)
    assert d.step(packet("10:10", b2, levels=levels), [b1, b2]) == "POSITION_HELD"   # no second position
    b3 = bar("10:10", 23040, 23044, 23030, 23035)                       # fills at 23040
    assert d.step(packet("10:15", b3, levels=levels), [b1, b2, b3]) == "DISCRETIONARY_EXIT"
    assert "EXIT" not in kinds(tmp_path)                                # not at a price already seen
    b4 = bar("10:15", 23035, 23040, 23025, 23030)                       # began before the 10:15:02 decision
    d.step(packet("10:20", b4, levels=levels), [b1, b2, b3, b4])
    assert "EXIT" not in kinds(tmp_path)
    b5 = bar("10:20", 23033, 23040, 23025, 23030)
    d.step(packet("10:25", b5, levels=levels), [b1, b2, b3, b4, b5])
    exit_ = next(e for e in events(tmp_path) if e["kind"] == "EXIT")
    assert exit_["reason"] == "THESIS_INVALIDATED_BY_REVIEW" and exit_["exit"] == 23033


def test_atr_distance_targets_work_when_no_level_is_above(tmp_path):
    # 30 Oct replay: breakouts to new highs had no named level above to target.
    cand = call_candidate(action="PROPOSE_PAPER_ENTRY", trigger={"bar": "CLOSE", "op": "ABOVE", "level": "DAY_HIGH"},
                          invalidation={"bar": "CLOSE", "op": "BELOW", "level": "OR_HIGH"},
                          stop_level="ATR_1", target_level="ATR_3")
    d, _ = desk(tmp_path, cand)
    b1 = bar("10:00", 23050, 23066, 23048, 23065)                       # closes above DAY_HIGH 23060
    assert d.step(packet("10:05", b1, atr=20.0), [b1]) == "ENTRY_PROPOSED"
    pending = d.state["pending"]
    assert pending["stop"] == 23040.0 and pending["target"] == 23120.0  # 23060 -/+ 1 and 3 ATR
    with pytest.raises(RecordError):
        validate(call_candidate(trigger={"bar": "CLOSE", "op": "ABOVE", "level": "ATR_2"}))


def test_proposal_whose_invalidation_already_fired_is_rejected(tmp_path):
    # Codex review: trigger and invalidation both true on the last bar must not enter.
    cand = call_candidate(action="PROPOSE_PAPER_ENTRY", trigger={"bar": "HIGH", "op": "ABOVE", "level": "OR_HIGH"},
                          invalidation={"bar": "LOW", "op": "BELOW", "level": "VWAP"})
    d, _ = desk(tmp_path, cand)
    b1 = bar("09:55", 23020, 23045, 22995, 23020)
    assert d.step(packet("10:00", b1), [b1]) == "CANDIDATE_REJECTED"
    assert d.state["pending"] is None and d.state["active"] is None


def test_an_expired_candidate_cannot_trigger(tmp_path):
    # Codex review: expiry is checked before the trigger.
    levels = {**LEVELS, "SUPPORT": 23015.0}
    d, _ = desk(tmp_path, call_candidate(expiry_minutes=15))
    b1 = bar("09:55", 23020, 23035, 23015, 23030)
    d.step(packet("10:00", b1, levels=levels), [b1])                    # expires 10:15:02
    late = bar("10:15", 23030, 23050, 23028, 23045)                     # closes 10:20, trigger true
    d.step(packet("10:20", late, levels=levels), [b1, late])
    assert "EXPIRED" in kinds(tmp_path) and "TRIGGERED" not in kinds(tmp_path)


def test_fill_needs_the_very_next_bar_and_passes_the_limits_again(tmp_path):
    levels = {**LEVELS, "SUPPORT": 23015.0}
    d, _ = desk(tmp_path, call_candidate(action="PROPOSE_PAPER_ENTRY"))
    b1 = bar("09:55", 23030, 23046, 23028, 23045)
    d.step(packet("10:00", b1, levels=levels), [b1])
    skipped = bar("10:10", 23045, 23050, 23040, 23046)                  # the 10:05 fill bar was never seen
    d.step(packet("10:15", skipped, levels=levels), [b1, skipped])
    # The gap while the entry was pending makes it unresolved (no result, session excluded).
    assert "POSITION_UNRESOLVED" in kinds(tmp_path)
    assert d.state["entries"] == 0 and d.state["position"] is None and d.state["pending"] is None

    gap = tmp_path / "gap"
    d2 = Desk("full", gap / "full", object(), None, author=Script(call_candidate(action="PROPOSE_PAPER_ENTRY")))
    d2.step(packet("10:00", b1, levels=levels), [b1])
    mid = bar("10:00", 23045, 23060, 23040, 23055)
    jump = bar("10:05", 23070, 23080, 23060, 23075)                     # opens 25 pts higher: plan no longer pays
    d2.step(packet("10:05", mid, levels=levels), [b1, mid])
    d2.step(packet("10:10", jump, levels=levels), [b1, mid, jump])
    assert "at the fill price 23070.00" in events(gap)[-1]["reason"] and d2.state["position"] is None


def test_gaps_through_the_stop_fill_at_the_open(tmp_path):
    # Codex review: a stop that never traded must not be the fill.
    levels = {**LEVELS, "SUPPORT": 23015.0}
    d, _ = desk(tmp_path, call_candidate(action="PROPOSE_PAPER_ENTRY"))
    b1 = bar("09:55", 23030, 23046, 23028, 23045)
    d.step(packet("10:00", b1, levels=levels), [b1])
    mid, fill = bar("10:00", 23045, 23050, 23040, 23046), bar("10:05", 23045, 23050, 23040, 23046)
    d.step(packet("10:05", mid, levels=levels), [b1, mid])
    d.step(packet("10:10", fill, levels=levels), [b1, mid, fill])
    gap = bar("10:10", 23000, 23010, 22990, 23005)                      # opens below the 23015 stop
    d.step(packet("10:15", gap, levels=levels), [b1, mid, fill, gap])
    exit_ = next(e for e in events(tmp_path) if e["kind"] == "EXIT")
    assert exit_["reason"] == "STOP_GAP" and exit_["exit"] == 23000 and exit_["net_points"] == -45 - 9

    put = tmp_path / "put"
    levels = {**LEVELS, "RESISTANCE": 22995.0, "PDL": 22900.0}
    cand = put_candidate(action="PROPOSE_PAPER_ENTRY", trigger={"bar": "CLOSE", "op": "BELOW", "level": "OR_LOW"},
                         invalidation={"bar": "CLOSE", "op": "ABOVE", "level": "PDH"})
    d2 = Desk("full", put / "full", object(), None, author=Script(cand))
    p1 = bar("09:55", 22985, 22990, 22970, 22975)
    d2.step(packet("10:00", p1, levels=levels), [p1])
    mid, fill = bar("10:00", 22975, 22980, 22970, 22974), bar("10:05", 22975, 22980, 22970, 22974)
    d2.step(packet("10:05", mid, levels=levels), [p1, mid])
    d2.step(packet("10:10", fill, levels=levels), [p1, mid, fill])
    gap = bar("10:10", 23010, 23020, 23000, 23015)                      # opens above the 22995 stop
    d2.step(packet("10:15", gap, levels=levels), [p1, mid, fill, gap])
    exit_ = next(e for e in events(put) if e["kind"] == "EXIT")
    assert exit_["reason"] == "STOP_GAP" and exit_["exit"] == 23010


def test_stale_data_at_the_fill_cancels_the_entry(tmp_path):
    # Codex review: a healthy decision followed by an unhealthy fill cycle must not open.
    levels = {**LEVELS, "SUPPORT": 23015.0}
    d, _ = desk(tmp_path, call_candidate(action="PROPOSE_PAPER_ENTRY"))
    b1 = bar("09:55", 23030, 23046, 23028, 23045)
    d.step(packet("10:00", b1, levels=levels), [b1])
    mid, fill = bar("10:00", 23045, 23050, 23040, 23046), bar("10:05", 23045, 23050, 23040, 23046)
    d.step(packet("10:05", mid, blocked=True, levels=levels), [b1, mid])   # unhealthy at the fill moment
    d.step(packet("10:10", fill, levels=levels), [b1, mid, fill])
    rejected = next(e for e in events(tmp_path) if e["kind"] == "ENTRY_REJECTED")
    assert "at the fill moment" in rejected["reason"] and d.state["position"] is None and d.state["entries"] == 0


def test_fill_health_comes_from_the_fill_moment_not_from_later(tmp_path):
    # Codex review: health seen after the fill bar closed must neither erase nor allow a fill.
    levels = {**LEVELS, "SUPPORT": 23015.0}
    d, _ = desk(tmp_path, call_candidate(action="PROPOSE_PAPER_ENTRY"))
    b1 = bar("09:55", 23030, 23046, 23028, 23045)
    d.step(packet("10:00", b1, levels=levels), [b1])                    # fill bar 10:05
    mid = bar("10:00", 23045, 23050, 23040, 23046)
    d.step(packet("10:05", mid, levels=levels), [b1, mid])              # 10:05:02 healthy: the fill moment
    fill = bar("10:05", 23045, 23050, 23040, 23046)
    d.step(packet("10:10", fill, blocked=True, levels=levels), [b1, mid, fill])   # later fault: irrelevant
    assert d.state["position"] is not None and "ENTRY" in kinds(tmp_path)

    outage = tmp_path / "outage"
    d2 = Desk("full", outage / "full", object(), None, author=Script(call_candidate(action="PROPOSE_PAPER_ENTRY")))
    d2.step(packet("10:00", b1, levels=levels), [b1])
    later = bar("10:10", 23046, 23050, 23040, 23047)                    # desk was down 10:05-10:10
    d2.step(packet("10:15", later, levels=levels), [b1, mid, fill, later])
    assert "ENTRY_UNRESOLVED" in [e["kind"] for e in events(outage)] and d2.state["position"] is None
    assert d2.state["entries"] == 0


def test_service_retries_initialisation_without_losing_its_own_lock(tmp_path, monkeypatch):
    # Codex review: an OSError after the lock is held must not look like a second desk.
    import importlib.util, sys as _sys
    spec = importlib.util.spec_from_file_location("thesis_desk_script", "scripts/thesis_desk.py")
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    attempts = {"n": 0}

    def flaky():
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise PermissionError("locked")
        return "ready"
    assert script.retrying(flaky, tmp_path, sleep=lambda s: None) == "ready" and attempts["n"] == 2
    (tmp_path / "THESIS_DESK_STOP").write_text("", encoding="utf-8")
    def always():
        raise PermissionError("locked")
    assert script.retrying(always, tmp_path, sleep=lambda s: None) is script.STOPPED

    released = []

    class Lock:
        def __init__(self, path): pass
        def acquire(self): return True
        def release(self): released.append(True)
    monkeypatch.setattr(script, "SessionLock", Lock)
    monkeypatch.setattr(script, "load_settings", lambda: type("S", (), {"storage": type("T", (), {
        "data_path": staticmethod(lambda: tmp_path)})(), "ai": None})())
    monkeypatch.setattr(script.desk_ai, "transport_for", lambda config: None)
    calls = {"n": 0}

    def rates():
        calls["n"] += 1
        if calls["n"] == 1:
            raise PermissionError("history locked")
        return object()
    monkeypatch.setattr(script.evidence, "BaseRates", rates)
    monkeypatch.setattr(script, "serve", lambda *args: 0)
    monkeypatch.setattr(script.time, "sleep", lambda s: None)
    (tmp_path / "THESIS_DESK_STOP").unlink()
    assert script.run_service() == 0 and calls["n"] == 2 and released == [True]


def test_an_invalidation_after_the_fill_moment_closes_instead_of_erasing(tmp_path):
    # Codex review: later evidence cannot erase a fill whose moment has passed.
    levels = {**LEVELS, "SUPPORT": 23015.0}
    d, _ = desk(tmp_path, call_candidate(action="PROPOSE_PAPER_ENTRY"), record(action="INVALIDATE_CANDIDATE"))
    b1 = bar("09:55", 23030, 23046, 23028, 23045)
    d.step(packet("10:00", b1, levels=levels), [b1])                    # fill bar 10:05
    mid = bar("10:00", 23045, 23050, 23040, 23046)
    assert d.step(packet("10:05", mid, levels=levels), [b1, mid]) == "DISCRETIONARY_EXIT"   # at 10:05:02
    fill = bar("10:05", 23045, 23050, 23040, 23046)
    d.step(packet("10:10", fill, levels=levels), [b1, mid, fill])
    assert "ENTRY" in kinds(tmp_path) and "ENTRY_CANCELLED" not in kinds(tmp_path)
    nxt = bar("10:10", 23044, 23050, 23040, 23046)
    d.step(packet("10:15", nxt, levels=levels), [b1, mid, fill, nxt])
    exit_ = next(e for e in events(tmp_path) if e["kind"] == "EXIT")
    assert exit_["reason"] == "THESIS_INVALIDATED_BY_REVIEW" and exit_["exit"] == 23044


def test_sessions_need_complete_data_and_nothing_left_open(tmp_path):
    day_dir = tmp_path / DAY.isoformat()
    candles = [[(at("09:15") + timedelta(minutes=5 * i)).isoformat(), evidence.INDEX_KEY, 5, 23000, 23003, 22997,
                23001, 0, 0, 0, "true"] for i in range(72)]
    write_csv(day_dir / "candles_5m.csv", ["timestamp", "instrument_key", "interval_minutes", "open", "high", "low",
                                           "close", "volume", "turnover", "tick_count", "closed"], candles)
    root = tmp_path / "desk"
    for arm in ("full", "price_only"):
        (root / arm).mkdir(parents=True)
        docs = [{"as_of": (at("09:20") + timedelta(minutes=5 * i, seconds=2)).isoformat(), "record": record()}
                for i in range(71)]
        (root / arm / "records.jsonl").write_text("\n".join(map(json.dumps, docs)) + "\n", encoding="utf-8")
    (root / "full" / "state.json").write_text(json.dumps({"position": {"id": "x"}, "pending": None}))
    assert not score.score_day(DAY, root, day_dir)["arms"]["price_only"]["eligible"]   # no state file
    (root / "price_only" / "state.json").write_text("{not json")
    assert not score.score_day(DAY, root, day_dir)["arms"]["price_only"]["state_readable"]
    (root / "price_only" / "state.json").write_text(json.dumps({"position": None, "pending": None}))
    result = score.score_day(DAY, root, day_dir)
    assert result["arms"]["price_only"]["eligible"]
    (root / "price_only" / "events.jsonl").write_text(json.dumps(
        {"kind": "ENTRY_UNRESOLVED", "at": at("10:05").isoformat(), "record_id": "p-1"}) + "\n", encoding="utf-8")
    assert not score.score_day(DAY, root, day_dir)["arms"]["price_only"]["eligible"]   # unknown outcome
    (root / "price_only" / "events.jsonl").unlink()
    result = score.score_day(DAY, root, day_dir)
    assert result["market_data_complete"]
    assert result["arms"]["price_only"]["eligible"] and result["arms"]["price_only"]["coverage"] == 1.0
    assert result["arms"]["full"]["unresolved_at_end"] and not result["arms"]["full"]["eligible"]


def test_a_resumed_desk_cannot_vouch_for_fill_health_late(tmp_path):
    # Codex review: live, the observation time is the wall clock, not the snapshot stamp.
    levels = {**LEVELS, "SUPPORT": 23015.0}
    clock = {"now": at("10:00") + timedelta(seconds=5)}
    d = Desk("full", tmp_path / "full", object(), None, author=Script(call_candidate(action="PROPOSE_PAPER_ENTRY")),
             clock=lambda: clock["now"])
    b1 = bar("09:55", 23030, 23046, 23028, 23045)
    d.step(packet("10:00", b1, levels=levels), [b1])                    # fill bar 10:05
    clock["now"] = at("10:08")                                          # resumed late, snapshot still 10:05:02
    mid = bar("10:00", 23045, 23050, 23040, 23046)
    d.step(packet("10:05", mid, levels=levels), [b1, mid])
    assert d.state["pending"]["fill_health"]["state"] == "UNKNOWN"


def test_a_missing_bar_while_held_leaves_the_outcome_unresolved(tmp_path):
    # Codex review: a stop could have fired in the missing bar; no result is recorded.
    levels = {**LEVELS, "SUPPORT": 23015.0}
    d, _ = desk(tmp_path, call_candidate(action="PROPOSE_PAPER_ENTRY"))
    b1 = bar("09:55", 23030, 23046, 23028, 23045)
    d.step(packet("10:00", b1, levels=levels), [b1])
    mid, fill = bar("10:00", 23045, 23050, 23040, 23046), bar("10:05", 23045, 23050, 23040, 23046)
    d.step(packet("10:05", mid, levels=levels), [b1, mid])
    d.step(packet("10:10", fill, levels=levels), [b1, mid, fill])
    assert d.state["position"] is not None
    after = bar("10:15", 23090, 23105, 23085, 23100)                    # 10:10 bar missing, then the target
    d.step(packet("10:20", after, levels=levels), [b1, mid, fill, after])
    assert "POSITION_UNRESOLVED" in kinds(tmp_path) and "EXIT" not in kinds(tmp_path)
    assert d.state["position"] is None


def test_invalidation_before_the_fill_cancels_the_entry(tmp_path):
    levels = {**LEVELS, "SUPPORT": 23015.0}
    d, _ = desk(tmp_path, call_candidate(action="PROPOSE_PAPER_ENTRY"))
    b1 = bar("09:55", 23030, 23046, 23028, 23045)
    d.step(packet("10:00", b1, levels=levels), [b1])
    broke = bar("10:00", 23045, 23046, 22990, 22995)                    # closes below VWAP before the fill
    d.step(packet("10:05", broke, levels=levels), [b1, broke])
    assert "ENTRY_CANCELLED" in kinds(tmp_path) and d.state["entries"] == 0 and d.state["pending"] is None


def flaky_writes(monkeypatch, fail_on):
    real, calls = desk_module.atomic_json, {"n": 0}

    def flaky(path, value, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] == fail_on:
            raise PermissionError("locked")
        return real(path, value, *args, **kwargs)
    monkeypatch.setattr(desk_module, "atomic_json", flaky)


def test_a_cycle_decided_but_not_published_is_finished_without_a_second_ai_call(tmp_path, monkeypatch):
    # Codex review: the decision must not be re-asked (a different answer could contradict the ledger).
    levels = {**LEVELS, "SUPPORT": 23015.0}
    d, author = desk(tmp_path, call_candidate(action="PROPOSE_PAPER_ENTRY"), record())
    b1 = bar("09:55", 23030, 23046, 23028, 23045)
    flaky_writes(monkeypatch, fail_on=2)                                # cycle.json written, state.json fails
    with pytest.raises(PermissionError):
        d.step(packet("10:00", b1, levels=levels), [b1])
    assert d.step(packet("10:00", b1, levels=levels), [b1]) == "ALREADY_DONE"
    assert len(author.payloads) == 1 and d.state["pending"] is not None
    assert not (tmp_path / "full" / "cycle.json").exists()
    ids = [e["id"] for e in events(tmp_path)]
    assert len(ids) == len(set(ids)) and kinds(tmp_path).count("ENTRY_ACCEPTED") == 1
    reloaded = Desk("full", tmp_path / "full", object(), None, author=Script())
    assert reloaded.state["pending"]["fill_bar"].startswith(f"{DAY}T10:05")


def test_a_crash_after_the_decision_is_recovered_on_restart(tmp_path, monkeypatch):
    levels = {**LEVELS, "SUPPORT": 23015.0}
    d, author = desk(tmp_path, call_candidate(action="PROPOSE_PAPER_ENTRY"))
    b1 = bar("09:55", 23030, 23046, 23028, 23045)
    flaky_writes(monkeypatch, fail_on=2)
    with pytest.raises(PermissionError):
        d.step(packet("10:00", b1, levels=levels), [b1])
    monkeypatch.undo()
    restarted = Desk("full", tmp_path / "full", object(), None, author=Script())
    assert restarted.state["last_as_of"].startswith(f"{DAY}T10:00:02") and restarted.state["pending"]
    assert kinds(tmp_path).count("ENTRY_ACCEPTED") == 1


def test_a_failure_before_the_decision_is_saved_publishes_nothing(tmp_path, monkeypatch):
    d, author = desk(tmp_path, call_candidate(), call_candidate())
    b1 = bar("09:55", 23020, 23035, 23015, 23030)
    flaky_writes(monkeypatch, fail_on=1)                                # cycle.json itself fails
    with pytest.raises(PermissionError):
        d.step(packet("10:00", b1), [b1])
    assert events(tmp_path) == [] and d.state["last_as_of"] is None
    assert d.step(packet("10:00", b1), [b1]) == "PREPARED" and kinds(tmp_path) == ["PREPARED"]


def test_an_entry_decided_too_long_after_its_evidence_is_refused(tmp_path):
    # Codex review: freshness is rechecked at the moment of the decision.
    levels = {**LEVELS, "SUPPORT": 23015.0}

    def slow(transport, config, payload):
        return validate(call_candidate(action="PROPOSE_PAPER_ENTRY")), {"latency_seconds": 150.0, "error": None}
    d = Desk("full", tmp_path / "full", object(), None, author=slow)
    b1 = bar("09:55", 23030, 23046, 23028, 23045)
    d.step(packet("10:00", b1, levels=levels), [b1])
    assert "after its evidence" in next(e for e in events(tmp_path) if e["kind"] == "ENTRY_REJECTED")["reason"]


def test_a_slow_ai_answer_fills_after_it_was_given(tmp_path):
    # Codex review: the fill bar follows the moment the AI answered, not the snapshot.
    levels = {**LEVELS, "SUPPORT": 23015.0}
    author = Script(call_candidate(action="PROPOSE_PAPER_ENTRY"))
    d = Desk("full", tmp_path / "full", object(), None, author=author, clock=lambda: at("10:05") + timedelta(seconds=1))
    b1 = bar("09:55", 23030, 23046, 23028, 23045)
    d.step(packet("10:04", b1, levels=levels), [b1])                    # evidence 10:04:02, answered 10:05:01
    assert d.state["pending"]["fill_bar"].startswith(f"{DAY}T10:10")

    replay = tmp_path / "replay"

    def slow(transport, config, payload):
        return validate(call_candidate(action="PROPOSE_PAPER_ENTRY")), {"latency_seconds": 100.0, "error": None}
    d2 = Desk("full", replay / "full", object(), None, author=slow)
    d2.step(packet("10:03", b1, levels=levels), [b1])                   # 10:03:02 + 100 s = 10:04:42
    assert d2.state["pending"]["fill_bar"].startswith(f"{DAY}T10:05")


def test_a_torn_ledger_line_does_not_swallow_the_next_record(tmp_path):
    # Codex review: a crash fragment without a newline must not merge with the next append.
    d, _ = desk(tmp_path, call_candidate())
    (tmp_path / "full").mkdir(parents=True, exist_ok=True)
    (tmp_path / "full" / "events.jsonl").write_text('{"id": "torn', encoding="utf-8")
    b1 = bar("09:55", 23020, 23035, 23015, 23030)
    d.step(packet("10:00", b1), [b1])
    assert "PREPARED" in [e["kind"] for e in desk_module._lines(tmp_path / "full" / "events.jsonl")]


def test_the_ai_sees_level_distances_and_why_code_refused_it(tmp_path):
    sources, _ = session(tmp_path / "s")
    p = evidence.build(sources, DAY, at("09:30") + timedelta(seconds=5))
    assert p["level_distance_atr"]["PDH"] == round((23100 - p["spot"]) / 25, 2)
    levels = {**LEVELS, "SUPPORT": 23015.0}
    d, author = desk(tmp_path, call_candidate(action="PROPOSE_PAPER_ENTRY", target_level="RESISTANCE"), record())
    b1 = bar("09:55", 23030, 23046, 23028, 23045)
    d.step(packet("10:00", b1, levels=levels), [b1])                    # target 5 pts away: refused
    b2 = bar("10:00", 23045, 23050, 23040, 23046)
    d.step(packet("10:05", b2, levels=levels), [b1, b2])
    refused = author.payloads[1]["refused_since_last_record"]
    assert refused and "reward after cost" in refused[0]["reason"]


def test_ai_failure_never_raises_or_leaks_text():
    def boom(config, payload):
        raise RuntimeError("secret-looking provider text sk-123")
    result, meta = desk_ai.author(boom, None, {})
    assert result is None and meta["error"] == "OTHER_ERROR"
    result, meta = desk_ai.author(lambda c, p: "not json", None, {})
    assert result is None and meta["error"] == "RecordError"
    good = json.dumps(call_candidate())
    assert desk_ai.author(lambda c, p: "```json\n" + good + "\n```", None, {})[0]["direction"] == "CALL"


# ---------------------------------------------------------------- evidence

def write_csv(path, header, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)


SNAP_HEADER = ["timestamp", "candle_start", "spot", "regime", "structure", "ema_fast", "ema_mid", "ema_slow", "vwap",
               "rsi", "macd_histogram", "atr", "opening_range_high", "opening_range_low", "previous_day_high",
               "previous_day_low", "previous_day_close", "swing_high", "swing_low", "nearest_support",
               "nearest_resistance", "max_call_oi_strike", "max_put_oi_strike", "atm_strike", "pcr_oi",
               "atm_straddle", "feed_state", "system_health", "indicators_ready"]


def snap(clock, spot, feed="CONNECTED"):
    return [f"{DAY}T{clock}:02+05:30", "", spot, "TRENDING_UP", "RANGE", spot - 5, spot - 10, spot - 20, spot - 15,
            55, 1, 25, 23040, 22980, 23100, 22900, 22990, 23060, 22950, 23000, 23050, 23200, 22800, 23000,
            1.1, 250, feed, "HEALTHY", "true"]


def session(tmp_path, clocks=("09:20", "09:25", "09:30")):
    day_dir = tmp_path / DAY.isoformat()
    write_csv(day_dir / "market_snapshots.csv", SNAP_HEADER, [snap(c, 23000 + i) for i, c in enumerate(clocks)])
    candles = []
    for i, c in enumerate(clocks):
        start = (at(c) - timedelta(minutes=5)).isoformat()
        candles.append([start, evidence.INDEX_KEY, 5, 23000, 23010, 22990, 23000 + i, 0, 0, 0, "true"])
    write_csv(day_dir / "candles_5m.csv", ["timestamp", "instrument_key", "interval_minutes", "open", "high", "low",
                                           "close", "volume", "turnover", "tick_count", "closed"], candles)
    write_csv(day_dir / "option_chain.csv", ["timestamp", "expiry", "spot", "strike", "ce_ask", "pe_ask"],
              [[f"{DAY}T{c}:02+05:30", "2026-11-03", 23000, 23000, 100 + i, 90 + i] for i, c in enumerate(clocks)])
    intel = tmp_path / "intel"
    (intel / "news_sentiment").mkdir(parents=True)
    docs = [{"available_at": f"{DAY}T09:21:00+05:30", "payload": {"article_id": "a", "materiality": "HIGH",
             "relevance": "DIRECT", "sentiment": "NEGATIVE", "rationale": "r1"}},
            {"available_at": f"{DAY}T09:22:00+05:30", "payload": {"article_id": "a", "materiality": "HIGH",
             "relevance": "DIRECT", "sentiment": "NEGATIVE", "rationale": "revision"}},
            {"available_at": f"{DAY}T09:31:00+05:30", "payload": {"article_id": "b", "materiality": "HIGH",
             "relevance": "DIRECT", "sentiment": "POSITIVE", "rationale": "later"}}]
    (intel / "news_sentiment" / f"{DAY}.jsonl").write_text("\n".join(map(json.dumps, docs)) + "\n", encoding="utf-8")
    return evidence.Sources(day_dir, intel_dir=intel, calendar=tmp_path / "none.csv"), day_dir


def test_packet_uses_only_what_was_available_at_the_cycle(tmp_path):
    sources, day_dir = session(tmp_path)
    p = evidence.build(sources, DAY, at("09:25") + timedelta(seconds=30))
    assert p["as_of"].startswith(f"{DAY}T09:25:02")
    assert p["structure"]["last_bar"]["start"] == "09:20"               # the 09:25 bar had not closed
    assert p["options_economics"]["ce"]["ask"] == 101                   # chain snapshot of that cycle
    assert p["news"]["material_articles"]["NEGATIVE"] == 1               # one article, two revisions
    assert p["news"]["material_articles"]["POSITIVE"] == 0               # 09:31 item not yet available
    assert p["economics_global"]["calendar"]["status"] == "UNAVAILABLE"
    # Appending future rows must not change the earlier packet (no look-ahead).
    before = json.dumps(p, sort_keys=True)
    with (day_dir / "market_snapshots.csv").open("a", newline="", encoding="utf-8") as handle:
        csv.writer(handle).writerow(snap("09:35", 23999))
    again = evidence.build(evidence.Sources(day_dir, intel_dir=tmp_path / "intel", calendar=tmp_path / "none.csv"),
                           DAY, at("09:25") + timedelta(seconds=30))
    assert json.dumps(again, sort_keys=True) == before


def test_stale_snapshot_and_feed_fault_block_entries(tmp_path):
    sources, _ = session(tmp_path)
    p = evidence.build(sources, DAY, at("09:30") + timedelta(minutes=9))
    assert p["entry_blocked_by_data"] and any("older than 7" in s for s in p["missing_or_stale"])
    day_dir = tmp_path / "f" / DAY.isoformat()
    write_csv(day_dir / "market_snapshots.csv", SNAP_HEADER, [snap("09:20", 23000, feed="RECONNECTING")])
    p = evidence.build(evidence.Sources(day_dir, intel_dir=tmp_path / "x", calendar=tmp_path / "none.csv"),
                       DAY, at("09:20") + timedelta(seconds=5))
    assert p["entry_blocked_by_data"] and "feed state RECONNECTING" in p["missing_or_stale"]


def test_a_missing_latest_bar_blocks_entries(tmp_path):
    # Codex review: fresh snapshots must not authorise entries on a stalled candle store.
    sources, day_dir = session(tmp_path)
    rows = (day_dir / "candles_5m.csv").read_text(encoding="utf-8").splitlines()
    (day_dir / "candles_5m.csv").write_text("\n".join(rows[:-1]) + "\n", encoding="utf-8")
    p = evidence.build(evidence.Sources(day_dir, intel_dir=tmp_path / "intel", calendar=tmp_path / "none.csv"),
                       DAY, at("09:30") + timedelta(seconds=5))
    assert p["entry_blocked_by_data"]
    assert any(s.startswith("latest closed 5m bar missing") for s in p["missing_or_stale"])


def test_replays_do_not_read_the_current_manual_calendar(tmp_path):
    # Codex review: calendar rows have no availability time; a replay must not see later edits.
    sources, day_dir = session(tmp_path)
    replay = evidence.Sources(day_dir, intel_dir=tmp_path / "intel", calendar=evidence.CALENDAR, replay=True)
    p = evidence.build(replay, DAY, at("09:30") + timedelta(seconds=5))
    assert p["economics_global"]["calendar"]["status"] == "UNAVAILABLE"
    assert "not point-in-time" in p["economics_global"]["calendar"]["reason"]


def test_a_failed_read_is_retried_not_cached_as_empty(tmp_path, monkeypatch):
    # Codex review: a transient Windows lock must not hide an unchanged file for the day.
    sources, day_dir = session(tmp_path)
    real, failing = evidence._read_rows, {"on": True}

    def flaky(path):
        return None if failing["on"] else real(path)
    monkeypatch.setattr(evidence, "_read_rows", flaky)
    assert sources.rows("market_snapshots.csv") == []
    failing["on"] = False                                               # lock cleared, file unchanged
    assert len(sources.rows("market_snapshots.csv")) == 3


def test_price_only_packet_drops_news_global_and_order_flow(tmp_path):
    sources, _ = session(tmp_path)
    p = evidence.build(sources, DAY, at("09:30") + timedelta(seconds=5), price_only=True)
    assert not set(evidence.PRICE_ONLY_DROPS) & set(p)
    assert "structure" in p and "options_economics" in p


def test_missing_order_flow_or_news_does_not_block_entries(tmp_path):
    sources, _ = session(tmp_path)
    p = evidence.build(sources, DAY, at("09:30") + timedelta(seconds=5))
    assert p["participation"]["status"] == "UNAVAILABLE"
    assert "participation UNAVAILABLE" in p["missing_or_stale"] and not p["entry_blocked_by_data"]


def test_base_rates_use_only_history_before_the_live_sessions(tmp_path):
    rows = []
    for day in ("2026-10-06", "2026-10-07", "2026-10-09"):
        for i in range(75):
            t = datetime.fromisoformat(f"{day}T09:15:00+05:30") + timedelta(minutes=5 * i)
            price = 23000 + (i if day != "2026-10-09" else -10 * i)
            rows.append([t.isoformat(), price, price + 2, price - 2, price])
    write_csv(tmp_path / "NIFTY_5m_2026-10.csv", ["timestamp", "open", "high", "low", "close"], rows)
    rates = evidence.BaseRates(folder=tmp_path)
    assert all(v > 0 for values in rates.table.values() for v in values)  # the falling 9 Oct is excluded


def test_base_rates_need_the_bar_exactly_60_minutes_later(tmp_path):
    # Codex review: a gap must not turn twelve rows into a longer horizon.
    rows = []
    for i in range(75):
        if 20 <= i < 26:
            continue                                                    # 10:55-11:20 missing
        t = datetime.fromisoformat("2026-10-06T09:15:00+05:30") + timedelta(minutes=5 * i)
        rows.append([t.isoformat(), 23000 + i, 23002 + i, 22998 + i, 23000 + i])
    write_csv(tmp_path / "NIFTY_5m_2026-10.csv", ["timestamp", "open", "high", "low", "close"], rows)
    rates = evidence.BaseRates(folder=tmp_path)
    moves = [v for values in rates.table.values() for v in values]
    assert moves and all(v == 12 for v in moves)                        # always exactly 12 bars = 60 minutes
    # 72 bars to 15:10, 6 missing: 60 starts with a 15:10-or-earlier outcome, minus 6 missing
    # observations and 6 whose 60-minute bar is missing = 48
    assert len(moves) == 48


# ---------------------------------------------------------------- scorer

def test_scorer_leaves_windows_with_missing_bars_unresolved():
    # Codex review: a gap inside or at the end of a window is UNRESOLVED, not right or wrong.
    bars = [bar(f"10:{m:02d}", 23000, 23005, 22995, 23000 + i) for i, m in enumerate(range(0, 60, 5))]
    full = score.Path_(bars)
    assert full.exact_move(at("10:05") + timedelta(seconds=2), 30) == 6       # closes 10:05 -> 10:35
    gappy = score.Path_([b for b in bars if b["start"] != at("10:20")])
    assert gappy.exact_move(at("10:05") + timedelta(seconds=2), 30) is None   # interior bar missing
    assert full.exact_move(at("10:35") + timedelta(seconds=2), 30) is None    # endpoint beyond the data
    records = [{"as_of": (at("10:05") + timedelta(seconds=2)).isoformat(),
                "record": validate(call_candidate(expiry_minutes=30))}]
    assert score.assessment(records, gappy)["UNRESOLVED"] == 1


def test_sessions_without_enough_reviews_do_not_count(tmp_path):
    # Codex review: downtime must not advance the 20-session verdict as a zero-point session.
    reports = tmp_path / "reports"
    reports.mkdir()
    good = {"eligible": True, "trade_count": 1, "net_points": 10.0}
    down = {"eligible": False, "trade_count": 0, "net_points": 0.0}
    for day, arms in (("2026-11-02", {"full": good, "price_only": good}),
                      ("2026-11-03", {"full": down, "price_only": good})):
        (reports / f"{day}.json").write_text(json.dumps({"arms": arms, "engine": {"trade_count": 2,
                                                                                    "net_points": -5.0}}))
    (reports / "2026-11-04.json").write_text(json.dumps({"arms": {"price_only": good},
                                                         "engine": {"trade_count": 1, "net_points": 3.0}}))
    (reports / "2026-11-05.json").write_text('{"arms": {"full"')         # a truncated report
    totals = score.cumulative(reports)
    assert totals["unreadable_reports"] == ["2026-11-05.json"]
    assert totals["paired_sessions"] == 1                               # only 2 Nov had both arms eligible
    assert {name: t["net_points"] for name, t in totals["compare"].items()} == {
        "full": 10.0, "price_only": 10.0, "engine": -5.0}               # same days for all three
    assert totals["availability"]["full"] == {"eligible": 1, "ineligible": 1, "missing": 1}
    assert totals["availability"]["price_only"] == {"eligible": 3, "ineligible": 0, "missing": 0}


def test_scorer_labels_trades_assessment_and_arms(tmp_path):
    day_dir = tmp_path / DAY.isoformat()
    candles = []
    price = 23000.0
    for i in range(60):
        start = at("09:15") + timedelta(minutes=5 * i)
        candles.append([start.isoformat(), evidence.INDEX_KEY, 5, price, price + 3, price - 3, price + 2, 0, 0, 0, "true"])
        price += 2
    write_csv(day_dir / "candles_5m.csv", ["timestamp", "instrument_key", "interval_minutes", "open", "high", "low",
                                           "close", "volume", "turnover", "tick_count", "closed"], candles)
    write_csv(day_dir / "paper_trades.csv", ["direction", "entry_spot", "exit_spot"], [["PUT", 23050, 23080]])
    root = tmp_path / "desk"
    (root / "full").mkdir(parents=True)
    (root / "price_only").mkdir(parents=True)
    rec = {"as_of": at("10:00").isoformat(), "record": call_candidate(expiry_minutes=30), "outcome": "PREPARED",
           "missing_or_stale": []}
    (root / "full" / "records.jsonl").write_text(json.dumps(rec) + "\n", encoding="utf-8")
    evs = [{"kind": "PREPARED", "at": at("10:00").isoformat(), "record_id": "full-1", "direction": "CALL"},
           {"kind": "ENTRY", "at": at("10:10").isoformat(), "id": "full-20261102-1010", "direction": "CALL",
            "entry": 23046.0, "stop": 23020.0, "target": 23100.0, "opened_at": at("10:10").isoformat(),
            "record_id": "full-1"},
           {"kind": "EXIT", "at": at("10:45").isoformat(), "position_id": "full-20261102-1010", "direction": "CALL",
            "entry": 23046.0, "exit": 23100.0, "reason": "TARGET", "net_points": 45.0}]
    (root / "full" / "events.jsonl").write_text("\n".join(map(json.dumps, evs)) + "\n", encoding="utf-8")
    result = score.score_day(DAY, root, day_dir)
    full = result["arms"]["full"]
    assert result["expected_reviews"] == 71 and full["coverage"] == round(1 / 71, 3) and not full["eligible"]
    assert result["market_data_complete"] is False                      # 60 of 71 bars recorded
    assert full["assessment"]["CALL"] == {"right": 1, "wrong": 0, "hit_rate": 1.0}
    assert full["net_points"] == 45.0 and full["trades"][0]["timing"] in ("TIMELY", "LATE", "EARLY")
    assert result["arms"]["price_only"]["trade_count"] == 0
    assert result["engine"] == {"trade_count": 1, "net_points": -39.0}
    assert "FULL minus PRICE_ONLY: +45.0" in score.render(result)
