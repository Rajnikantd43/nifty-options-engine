"""Postmortem report: final-records gate, trade path labels, overlap caution. Fixture data only."""

import csv
import json
from datetime import date, datetime, timedelta

import pytest

from app.reports import postmortem as pm
from app.utils.time_utils import IST

DAY = date(2026, 10, 12)


def ist(h, m, s=0):
    return datetime(2026, 10, 12, h, m, s, tzinfo=IST)


def write_csv(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def seed(root, running=False):
    day = root / DAY.isoformat()
    (root / "runtime_status.json").write_text(json.dumps(
        {"timestamp": ist(15, 40).isoformat(), "running": running}), encoding="utf-8")
    trade = {"position_id": "P1", "trading_symbol": "NIFTY 22450 PE", "direction": "PUT", "lots": "1",
             "quantity": "65", "opened_at": ist(10, 30).isoformat(), "closed_at": ist(10, 40).isoformat(),
             "entry_premium": "89", "exit_premium": "80", "total_pnl": "-654", "exit_reason":
             "STRUCTURE_INVALIDATED", "entry_spot": "22466", "exit_spot": "22482", "stop": "22503",
             "target1": "22403", "highest_premium": "95", "status": "CLOSED"}
    write_csv(day / "paper_trades.csv", [dict(trade, status="OPEN", closed_at=""), trade])
    bars = []
    prices = [(10, 30, 22466, 22470, 22455), (10, 33, 22480, 22492, 22470),   # favour 11, then against 26
              (10, 50, 22420, 22425, 22400), (11, 0, 22300, 22310, 22290)]    # target reached after exit
    for h, m, c, hi, lo in prices:
        bars.append({"timestamp": ist(h, m).isoformat(), "instrument_key": pm.UNDERLYING,
                     "interval_minutes": "1", "open": c, "high": hi, "low": lo, "close": c, "closed": "true"})
    write_csv(day / "candles_1m.csv", bars)
    write_csv(day / "position_updates.csv", [{"timestamp": ist(10, 31).isoformat(), "spot": "22460", "premium": "92"}])
    write_csv(day / "signals.csv", [
        {"timestamp": ist(10, 30, 2).isoformat(), "candle_start": ist(10, 25).isoformat(), "final_decision": "BUY_PUT_ALERT",
         "regime": "TRENDING_DOWN", "structure": "LH_LL", "bullish_score": "1", "bearish_score": "8",
         "ai_decision": "PUT_SETUP", "ai_confidence": "MODERATE", "reward_risk": "1.56",
         "supporting_evidence": "a", "conflicting_evidence": "x | y"},
        {"timestamp": ist(10, 34).isoformat(), "candle_start": ist(10, 25).isoformat(), "final_decision": "EXIT_ALERT",
         "regime": "", "structure": "", "bullish_score": "", "bearish_score": "", "ai_decision": "",
         "ai_confidence": "", "reward_risk": "", "supporting_evidence": "", "conflicting_evidence": ""}])
    write_csv(day / "blocked_outcomes.csv", [
        {"decided_at": ist(11, m).isoformat(), "direction": "PUT", "stage": "RISK", "outcome": "TARGET"}
        for m in (0, 5, 10)] + [{"decided_at": ist(13, 0).isoformat(), "direction": "PUT", "stage": "AI",
                                  "outcome": "STOP"}])
    shadow = root / "shadow_agents" / DAY.isoformat()
    shadow.mkdir(parents=True)
    for minute in (15, 25):
        (shadow / f"cycle-10{minute}.json").write_text(json.dumps({
            "snapshot_time": ist(10, minute).isoformat(),
            "challenger": {"status": "AVAILABLE", "review": {"decision": "NO_TRADE", "confidence": "LOW"}},
            "debate": {"status": "NO_TRIGGER"}, "prediction": {"status": "AVAILABLE"},
            "shadow_agents": {"alerts": []},
            "evidence": {"intel_context": {"items": [{"headline": "h", "relevance": "INDIRECT", "materiality": "LOW"}]}},
        }), encoding="utf-8")
    return root


def test_refuses_before_final_shutdown(tmp_path):
    seed(tmp_path, running=True)
    with pytest.raises(pm.NotFinal):
        pm.build(tmp_path, DAY, ist(15, 35))
    assert pm.build(tmp_path, DAY, ist(15, 35) + timedelta(days=1))["finality"] == "FINAL"   # past day


def test_same_bar_touch_is_ambiguous():
    result = pm._after_exit("CALL", ist(10, 0), 90, 110,
                            [(ist(10, 1), 112, 88, 100)], DAY)
    assert result["first_after_exit"] == "AMBIGUOUS"
    assert pm._path_stats("CALL", 100, ist(10, 0), ist(10, 2),
                          [(ist(10, 0), 112, 88, 100)])[2] == "AMBIGUOUS"


def test_partial_exit_minute_excluded():
    assert pm._path_stats("CALL", 100, ist(10, 0), ist(10, 1, 20),
                          [(ist(10, 0), 105, 98, 102), (ist(10, 1), 130, 70, 100)]) == (2, 5, "UNKNOWN")


def test_trade_path_and_causes(tmp_path):
    report = pm.build(seed(tmp_path), DAY, ist(16, 0))
    (trade,) = report["trades"]
    assert trade["first_move"] == "WITH" and trade["max_adverse_spot"] == 26.0
    assert trade["after_exit"]["first_after_exit"] == "TARGET"
    causes = " ".join(trade["causes"])
    assert "EXIT_TOO_EARLY" in causes and "CONFLICTING_EVIDENCE: 2" in causes
    assert "CHALLENGER_DISSENT_UNINFORMATIVE" in causes and "all 2 reviews" in causes


def test_cycles_separate_intracycle_events_and_blocked_never_summed(tmp_path):
    report = pm.build(seed(tmp_path), DAY, ist(16, 0))
    assert report["cycles"]["scheduled_cycles"] == 1 and report["cycles"]["signal_rows"] == 2
    assert [e["decision"] for e in report["cycles"]["intracycle_events"]] == ["EXIT_ALERT"]
    blocked = report["blocked"]
    assert len(blocked["episodes"]) == 2 and "Never sum" in blocked["caution"]
    assert "net" not in json.dumps(blocked).lower().replace("never sum", "")
    assert "REPORT_ONLY" in report["mode"]


def test_write_produces_markdown_and_json_outside_the_journals(tmp_path):
    md, _ = pm.write(seed(tmp_path), DAY, ist(16, 0))
    assert md.parent == tmp_path / "research" / "postmortems" and md.with_suffix(".json").exists()
    assert "Likely causes (heuristic, not proven)" in md.read_text(encoding="utf-8")
    assert pm.weekly(tmp_path)["trades"] == 1
