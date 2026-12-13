"""Early-alert checks: observed facts only, one send per key, cooldowns and a daily cap."""

import csv
import json
from datetime import datetime, timedelta

from app.reports import early_alerts as ea
from app.utils.time_utils import IST

NOW = datetime(2026, 10, 14, 10, 0, tzinfo=IST)
DAY = NOW.date().isoformat()


def write_csv(path, header, rows):
    with open(path, "w", newline="", encoding="utf-8") as h:
        w = csv.writer(h)
        w.writerow(header)
        w.writerows(rows)


def write_jsonl(folder, records):
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / f"{DAY}.jsonl", "w", encoding="utf-8") as h:
        for r in records:
            h.write(json.dumps(r) + "\n")


def test_gap_compares_the_real_open_with_the_brief_estimate(tmp_path):
    write_csv(tmp_path / "candles_1m.csv", ["timestamp", "instrument_key", "open"],
              [[f"{DAY}T09:15:00+05:30", ea.NIFTY, 22580.0]])
    brief = {"lean": {"implied_open": 22639.0}, "session": {"close": 22722.0}}
    (a,) = ea.gap_check(tmp_path, brief, NOW)
    assert a["key"] == "gap" and "-59" in a["subject"] and "re-priced" in a["body"]
    assert ea.gap_check(tmp_path / "missing", brief, NOW) == []


def quote(key, price, minutes_ago):
    traded = NOW - timedelta(minutes=minutes_ago)
    return {"status": "OK", "payload": {"instrument_key": key, "last_price": price,
                                        "last_trade_time": traded.isoformat()}}


def test_global_move_is_measured_from_the_first_live_print(tmp_path):
    baseline = {}
    write_jsonl(tmp_path / "global_indices", [quote("GLOBAL_INDEX|DOW FUTURES", 50000.0, 2)])
    assert ea.global_check(tmp_path, baseline, NOW) == [] and baseline["GLOBAL_INDEX|DOW FUTURES"] == 50000.0
    write_jsonl(tmp_path / "global_indices", [quote("GLOBAL_INDEX|DOW FUTURES", 49700.0, 1),
                                              quote("GLOBAL_INDEX|^HSI", 1.0, 300)])     # stale: ignored
    (a,) = ea.global_check(tmp_path, baseline, NOW)
    assert a["key"] == "global:GLOBAL_INDEX|DOW FUTURES:DOWN" and "-0.60%" in a["subject"]


def test_news_alerts_only_for_new_high_importance_market_stories(tmp_path):
    started = NOW - timedelta(hours=1)

    def label(key, **kw):
        p = {"importance": "HIGH", "scope": "MARKET_WIDE", "nifty_impact": "NEGATIVE", "event_key": key,
             "headline": key, "theme": "GEOPOLITICS", "publisher": "X", "published_at": NOW.isoformat()}
        p.update(kw.pop("p", {}))
        return {"status": "OK", "available_at": kw.get("at", NOW).isoformat(), "payload": p}

    write_jsonl(tmp_path / "market_news", [
        label("war escalates"),
        label("old labelled", at=started - timedelta(minutes=5)),
        label("small", p={"importance": "MEDIUM"}),
        label("one stock", p={"scope": "SINGLE_STOCK"}),
        label("stale story", p={"published_at": (NOW - timedelta(hours=5)).isoformat()})])
    alerts = ea.news_check(tmp_path, started, NOW, seen={})
    assert [a["key"] for a in alerts] == ["news:war escalates"]


def test_vix_flow_and_fii_checks(tmp_path):
    write_csv(tmp_path / "market_snapshots.csv", ["timestamp", "vix"],
              [[f"{DAY}T09:20:00+05:30", 14.0], [f"{DAY}T10:00:00+05:30", 14.9]])
    assert [a["key"] for a in ea.vix_check(tmp_path, NOW)] == ["vix:5"]
    bars = [{"time": t, "delta_ratio": d, "max_gap_s": 2} for t, d in
            (("09:40", 0.3), ("09:45", -0.2), ("09:50", -0.3), ("09:55", -0.25))]
    spot = [{"close": 22500 + 10 * i} for i in range(7)]
    (f,) = ea.flow_check(bars, spot, NOW)
    assert "SELLING" in f["subject"] and "UNTESTED" in f["body"]
    assert ea.flow_check(bars[:-1] + [{"time": "09:55", "delta_ratio": 0.1, "max_gap_s": 2}], spot, NOW) == []
    rows = [{"collection_mode": "LIVE", "payload": {"kind": k, "segment": "NSE_EQ|CASH", "session_date": DAY,
                                                    "net_amount": v}} for k, v in (("FII", -1305.0), ("DII", 900.0))]
    write_jsonl(tmp_path / "institutional_flows", rows[:1])
    assert ea.institutional_check(tmp_path, NOW.date(), NOW) == []        # waits for both
    write_jsonl(tmp_path / "institutional_flows", rows)
    (i,) = ea.institutional_check(tmp_path, NOW.date(), NOW)
    assert "FII -1,305" in i["subject"] and "no next-day predictive value" in i["body"]


def test_admit_sends_each_key_once_respects_cooldown_and_cap():
    state = {"sent": {}, "last_by_kind": {}, "count": 0}
    a = lambda key, kind: {"key": key, "kind": kind}
    assert len(ea.admit([a("n1", "NEWS"), a("n2", "NEWS")], state, NOW, 8)) == 1      # cooldown
    assert ea.admit([a("n1", "NEWS")], state, NOW + timedelta(hours=1), 8) == []      # already sent
    assert len(ea.admit([a("n2", "NEWS")], state, NOW + timedelta(hours=1), 8)) == 1
    state["count"] = 8
    assert ea.admit([a("g", "GAP")], state, NOW, 8) == []                             # cap
    assert len(ea.admit([a("fii_dii", "FII_DII")], state, NOW, 8)) == 1               # exempt


def test_entry_flow_uses_only_clean_bars_before_the_alert(tmp_path):
    write_csv(tmp_path / "signals.csv", ["timestamp", "final_decision", "selected_contract"],
              [[f"{DAY}T10:30:02+05:30", "BUY_CALL_ALERT", "22550 CE"],
               [f"{DAY}T10:35:02+05:30", "NO_TRADE", ""]])
    bars = [{"time": "10:10", "delta_ratio": -0.3, "max_gap_s": 2},
            {"time": "10:15", "delta_ratio": -0.2, "max_gap_s": 2},
            {"time": "10:20", "delta_ratio": 0.1, "max_gap_s": 2},
            {"time": "10:25", "delta_ratio": 0.9, "max_gap_s": 40},       # gap: excluded
            {"time": "10:30", "delta_ratio": 0.9, "max_gap_s": 2}]        # after the alert: excluded
    (a,) = ea.entry_flow_check(tmp_path, bars, NOW)
    assert a["kind"] == "ENTRY_FLOW" and "DISAGREES" in a["subject"] and "sum -0.40" in a["body"]


def test_entry_flow_is_never_crowded_out_and_flow_is_limited_per_day():
    state = {"sent": {}, "last_by_kind": {}, "count": 8}
    assert len(ea.admit([{"key": "entry:1", "kind": "ENTRY_FLOW"}], state, NOW, 8)) == 1
    state = {"sent": {}, "last_by_kind": {}, "count": 0}
    sent = [ea.admit([{"key": f"flow:{i}", "kind": "FLOW"}], state, NOW + timedelta(hours=i), 8) for i in range(4)]
    assert sum(len(s) for s in sent) == 2


def test_order_tickets_are_priced_like_dry_fire_and_say_nothing_was_sent(tmp_path):
    write_csv(tmp_path / "option_chain.csv",
              ["timestamp", "ce_instrument_key", "ce_bid", "ce_ask", "ce_ltp", "pe_instrument_key", "pe_bid", "pe_ask", "pe_ltp"],
              [[f"{DAY}T09:59:58+05:30", "", "", "", "", "NSE_FO|PE1", 99.0, 100.0, 99.5],
               [f"{DAY}T10:04:40+05:30", "", "", "", "", "NSE_FO|PE1", 95.0, 96.0, 95.5]])
    header = ["position_id", "direction", "opened_at", "closed_at", "instrument_key", "trading_symbol",
              "quantity", "lots", "stop_premium", "stop", "target1", "target2", "entry_spot",
              "entry_premium", "exit_premium", "exit_reason", "total_pnl", "status"]
    rows = [["P1", "PUT", f"{DAY}T10:00:01+05:30", "", "NSE_FO|PE1", "NIFTY X PE", 130, 2, 90.0,
             1, 2, 3, 4, 100.0, "", "", "", "OPEN"],
            ["P1", "PUT", f"{DAY}T10:00:01+05:30", f"{DAY}T10:05:00+05:30", "NSE_FO|PE1", "NIFTY X PE", 130, 2,
             90.0, 1, 2, 3, 4, 100.0, 92.0, "STOP_LOSS", -1100, "CLOSED"]]
    write_csv(tmp_path / "paper_trades.csv", header, rows)
    entry, exit_ = ea.ticket_check(tmp_path, NOW, {f"{DAY}T10:00": "flow AGREES"})
    assert entry["kind"] == "TICKET" and "NOT SENT" in entry["body"]
    assert "limit 101.00" in entry["subject"]                    # ask 100 + 1%, rounded up to the tick
    assert "trigger Rs 90.00" in entry["body"] and "flow AGREES" in entry["body"]
    assert "lot about Rs 6,565" in entry["body"]                 # 101 x 65
    assert "Rs 90.15 (paper exit premium - 2%)" in exit_["body"]  # 20 s old quote ignored


def test_order_plan_sizes_from_the_real_balance_and_fails_closed():
    from app.config.settings import load_settings
    from app.execution.dryfire import SEND_ENABLED, order_plan
    settings = load_settings()
    row = {"instrument_key": "NSE_FO|PE1", "trading_symbol": "NIFTY X PE", "entry_premium": 100.0,
           "stop_premium": 95.0, "lots": 3, "entry_spot": 22700.0, "target1": 22660.0,
           "opened_at": NOW.isoformat()}
    quote = (NOW, 99.0, 100.0, 99.5)
    assert order_plan(row, quote, -0.5, None, settings, 65)["status"] == "FUNDS_UNKNOWN"
    poor = order_plan(row, quote, -0.5, 5000.0, settings, 65)
    assert poor["status"] == "NOT_AFFORDABLE" and poor["orders"] == [] and "1 lot needs" in poor["reason"]
    rich = order_plan(row, quote, -0.5, 1_000_000.0, settings, 65)
    assert rich["status"] == "PLANNED" and rich["lots"] == 3                 # capped at the engine's lots
    entry, stop, target = rich["orders"]
    assert (entry["side"], entry["order_type"], entry["price"], entry["quantity"]) == ("BUY", "LIMIT", 101.0, 195)
    assert (stop["order_type"], stop["trigger_price"], stop["price"]) == ("SL", 95.0, 90.25)
    assert target["price"] == 121.0 and "estimate" in rich["target_basis"]    # 101 + 0.5 x 40
    assert rich["send_enabled"] is False and SEND_ENABLED is False


def _trend_bars(closes, start=datetime(2026, 10, 15, 9, 15, tzinfo=IST)):
    rows, prev = [], closes[0]
    for i, c in enumerate(closes):
        rows.append({"timestamp": (start + timedelta(minutes=5 * i)).isoformat(), "open": str(prev),
                     "high": str(max(prev, c) + 2), "low": str(min(prev, c) - 2), "close": str(c), "closed": "true"})
        prev = c
    return rows


def test_trend_check_fires_once_rule_holds_with_fresh_bars():
    bars = _trend_bars([22670 + 12 * i for i in range(12)])        # 09:15..10:10, steady climb
    now = datetime(2026, 10, 15, 10, 15, 20, tzinfo=IST)
    got = ea.trend_check(bars, now)
    assert [a["key"] for a in got] == ["trend:UP"]
    assert "FAILED as a predictor" in got[0]["body"]


def test_trend_check_silent_on_chop_stale_bars_and_outside_window():
    chop = _trend_bars([22670 + (15 if i % 2 else -15) for i in range(12)])
    assert ea.trend_check(chop, datetime(2026, 10, 15, 10, 15, 20, tzinfo=IST)) == []
    climb = _trend_bars([22670 + 12 * i for i in range(12)])
    assert ea.trend_check(climb, datetime(2026, 10, 15, 10, 40, tzinfo=IST)) == []   # last bar 10:10 is stale
    assert ea.trend_check(climb, datetime(2026, 10, 15, 10, 0, tzinfo=IST)) == []    # before 10:15


def test_trend_check_down_and_large_giveback():
    down = _trend_bars([22670 - 12 * i for i in range(12)])
    assert ea.trend_check(down, datetime(2026, 10, 15, 10, 15, 20, tzinfo=IST))[0]["key"] == "trend:DOWN"
    faded = _trend_bars([22670 + 20 * i for i in range(8)] + [22770, 22740, 22720, 22700])
    assert ea.trend_day(faded)[0] is None                         # gave back more than 35%


def test_engine_blindness_alerts_only_when_seen_twice():
    now = datetime(2026, 10, 15, 12, 40, tzinfo=IST)
    fresh = {"timestamp": (now - timedelta(seconds=5)).isoformat(), "running": True,
             "ai_enabled": True, "ai_available": True, "storage_healthy": True}
    streak = {}
    assert ea.engine_health_check(fresh, now, streak) == []
    blind = dict(fresh, ai_available=False)
    assert ea.engine_health_check(blind, now, streak) == []                       # first sighting
    (a,) = ea.engine_health_check(blind, now + timedelta(seconds=20), streak)
    assert a["key"] == "ops:ai_unavailable" and a["kind"] == "OPS" and "AI_REQUIRED" in a["body"]
    assert ea.engine_health_check(fresh, now, streak) == [] and streak == {}       # recovery resets
    stale = dict(fresh, timestamp=(now - timedelta(minutes=10)).isoformat())
    ea.engine_health_check(stale, now, streak)
    assert ea.engine_health_check(stale, now, streak)[0]["key"] == "ops:engine_status"
    assert ea.engine_health_check(None, now, {"ops:engine_status": 1})[0]["key"] == "ops:engine_status"


def test_ai_out_of_credit_is_named_in_its_own_alert():
    """5 Nov: an empty AI balance blocked entries 09:40-14:20 behind a generic message."""
    now = datetime(2026, 11, 5, 10, 0, tzinfo=IST)
    blind = {"timestamp": (now - timedelta(seconds=5)).isoformat(), "running": True, "ai_enabled": True,
             "ai_available": False, "storage_healthy": True, "ai_recovery": {"error_category": "QUOTA"}}
    streak = {}
    assert ea.engine_health_check(blind, now, streak) == []                       # first sighting
    (a,) = ea.engine_health_check(blind, now + timedelta(seconds=20), streak)
    assert a["key"] == "ops:ai_no_credit" and a["kind"] == "OPS"
    assert "OUT OF CREDIT" in a["subject"] and "no restart needed" in a["body"]
    limited = dict(blind, ai_recovery={"error_category": "RATE_LIMIT"})
    ea.engine_health_check(limited, now, {})
    assert ea.engine_health_check(limited, now, {"ops:ai_unavailable": 1})[0]["key"] == "ops:ai_unavailable"


def test_engine_health_is_quiet_outside_market_hours_and_at_weekends():
    blind = {"timestamp": "2026-10-15T08:00:00+05:30", "running": False}
    assert ea.engine_health_check(blind, datetime(2026, 10, 15, 9, 10, tzinfo=IST), {"ops:engine_status": 5}) == []
    assert ea.engine_health_check(blind, datetime(2026, 10, 17, 11, 0, tzinfo=IST), {"ops:engine_status": 5}) == []


def _collector_status(intel, at, sources, state="RUNNING"):
    intel.mkdir(parents=True, exist_ok=True)
    (intel / "collector_status.json").write_text(json.dumps(
        {"state": state, "updated_at": at.isoformat(), "sources": sources}), encoding="utf-8")


def test_premarket_auth_failure_alerts_after_5_minutes_once_plus_one_reminder(tmp_path):
    """Passive pre-market token check: collector 401s only, never a broker call."""
    seen, sent = {}, []
    t = datetime(2026, 10, 21, 7, 40, tzinfo=IST)
    down = {"global_indices": {"at": t.isoformat(), "state": "UNAVAILABLE", "reason": "HTTP_401_TOKEN"}}
    while t <= datetime(2026, 10, 21, 9, 5, tzinfo=IST):
        _collector_status(tmp_path, t, down)
        for a in ea.premarket_source_check(tmp_path, t, seen):
            if a["key"] not in {s["key"] for s in sent}:
                sent.append(a)
        t += timedelta(minutes=1)
    assert [a["key"] for a in sent] == ["ops:premarket:AUTH_REQUIRED", "ops:premarket:AUTH_REQUIRED:reminder"]
    assert sent[0]["at"].startswith("2026-10-21T07:45") and sent[0]["kind"] == "OPS"
    assert "main.py login" in sent[0]["body"] and "global_indices" in sent[0]["body"]


def test_premarket_check_is_quiet_when_healthy_outside_window_weekend_holiday_or_resolved(tmp_path):
    t = datetime(2026, 10, 21, 8, 0, tzinfo=IST)
    ok = {"global_indices": {"at": t.isoformat(), "state": "OK", "reason": None}}
    down = {"global_indices": {"at": t.isoformat(), "state": "UNAVAILABLE", "reason": "HTTP_401_TOKEN"}}
    _collector_status(tmp_path, t, ok)
    assert ea.premarket_source_check(tmp_path, t, {}) == []
    _collector_status(tmp_path, t, down)
    seen = {"AUTH_REQUIRED": (t - timedelta(minutes=10)).isoformat()}
    assert ea.premarket_source_check(tmp_path, t.replace(hour=9, minute=30), dict(seen)) == []   # after window
    assert ea.premarket_source_check(tmp_path, t + timedelta(days=4), dict(seen)) == []          # Sunday
    assert ea.premarket_source_check(tmp_path, t, dict(seen), holidays=("2026-10-21",)) == []
    _collector_status(tmp_path, t, ok)
    ea.premarket_source_check(tmp_path, t, seen)
    assert seen == {}                                      # resolved: the 5-minute clock restarts
    _collector_status(tmp_path, t - timedelta(minutes=30), {})   # collector heartbeat stale
    seen = {"SOURCES_DOWN": (t - timedelta(minutes=6)).isoformat()}
    assert [a["key"] for a in ea.premarket_source_check(tmp_path, t, seen)] == ["ops:premarket:SOURCES_DOWN"]