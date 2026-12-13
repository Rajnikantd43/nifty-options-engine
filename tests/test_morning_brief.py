"""Morning brief: stored inputs only, freshness judged at brief time, ledger append-only."""

import csv
import json
from datetime import date, datetime, timedelta

from app.reports import morning_brief as mb
from app.utils.time_utils import IST

PREV, TODAY = date(2026, 10, 13), date(2026, 10, 14)
NOW = datetime(2026, 10, 14, 9, 0, tzinfo=IST)


def _bars(folder, day, start=22400.0, step=1.0):
    path = folder / "candles_5m.csv"
    new = not path.exists()
    with open(path, "a", newline="", encoding="utf-8") as h:
        w = csv.writer(h)
        if new:
            w.writerow(["timestamp", "instrument_key", "open", "high", "low", "close"])
        t = datetime(day.year, day.month, day.day, 9, 15, tzinfo=IST)
        price = start
        for _ in range(75):
            w.writerow([t.isoformat(), mb.NIFTY, price, price + 3, price - 2, price + step])
            price += step
            t += timedelta(minutes=5)


def _quote(key, price, change, traded, available):
    return {"source": "global_indices", "status": "OK", "available_at": available.isoformat(),
            "payload": {"instrument_key": key, "last_price": price, "net_change": change,
                        "last_trade_time": traded.isoformat()}}


def setup(tmp_path):
    data, intel = tmp_path / "data", tmp_path / "intel"
    prev = data / PREV.isoformat()
    prev.mkdir(parents=True)
    _bars(prev, date(2026, 10, 12), 22300.0, -0.5)
    _bars(prev, PREV, 22400.0, 1.0)              # closes at 22475, top of range
    close_at = datetime(2026, 10, 13, 15, 30, tzinfo=IST)
    records = [
        _quote(mb.GIFT, 22500.0, 0.0, close_at + timedelta(minutes=1), close_at + timedelta(minutes=2)),
        _quote(mb.GIFT, 22600.0, 50.0, NOW - timedelta(minutes=3), NOW - timedelta(minutes=2)),
        # Hang Seng traded yesterday afternoon: must not count as "Asia now".
        _quote("GLOBAL_INDEX|^HSI", 24000.0, -500.0, close_at - timedelta(hours=2), close_at - timedelta(hours=2)),
    ]
    for day in (PREV, TODAY):
        folder = intel / "global_indices"
        folder.mkdir(parents=True, exist_ok=True)
        with open(folder / f"{day.isoformat()}.jsonl", "w", encoding="utf-8") as h:
            for r in records:
                if r["available_at"][:10] == day.isoformat():
                    h.write(json.dumps(r) + "\n")
    return data, intel


def test_gap_comes_from_gift_since_nifty_close_and_stale_asia_is_ignored(tmp_path):
    data, intel = setup(tmp_path)
    brief = mb.build(data, intel, TODAY, NOW, tmp_path / "ledger.csv", ticks_dir=tmp_path / "none")
    assert brief["status"] == "OK" and brief["previous_day"] == PREV.isoformat()
    le = brief["lean"]
    assert le["gap_call"] == "UP" and round(le["implied_open"], 1) == round(brief["session"]["close"] + 100, 1)
    hsi = next(r for r in brief["globals"]["rows"] if r["key"] == "GLOBAL_INDEX|^HSI")
    assert hsi["status"] == "LAST_SESSION" and not hsi["traded_today"]
    assert not any(v["cue"].startswith("Asia") for v in le["votes"])
    assert brief["futures"]["status"] == "MISSING" and brief["options"]["status"] == "MISSING"
    subject, body = mb.render(brief)
    assert "gap UP" in subject and "UNTESTED" in body and "no data collected" in body
    assert f"History of this estimate ({mb.GAP_ESTIMATE_HISTORY})" in body
    assert "20 Oct 2026" in mb.GAP_ESTIMATE_HISTORY      # ends before the lean-v2 cohort (21 Oct)


def test_cohort_ledger_is_one_write_once_row_per_day_and_holds_no_outcome(tmp_path):
    """CM06 (2026-10-21): outcomes are no longer written into the ledger; the registered
    30-session evaluation binds them after release. Earlier this test asserted daily scoring."""
    data, intel = setup(tmp_path)
    ledger = tmp_path / "ledger.csv"
    brief = mb.build(data, intel, TODAY, NOW, ledger, ticks_dir=tmp_path / "none")
    assert mb.record_lean(ledger, TODAY, NOW, brief["session"], brief["lean"]) is True
    first = ledger.read_bytes()
    assert mb.record_lean(ledger, TODAY, NOW, brief["session"], brief["lean"]) is False
    today_dir = data / TODAY.isoformat()
    today_dir.mkdir()
    _bars(today_dir, TODAY, brief["session"]["close"] + 100, 1.0)
    assert mb.score_ledger(ledger, data, NOW + timedelta(days=1)) == 0
    assert ledger.read_bytes() == first                                   # never rewritten
    (row,) = mb.ledger_rows(ledger)
    assert not {"gap_correct", "lean_correct", "actual_open", "actual_close", "scored_at"} & set(row)
    assert row["generated_at"] == NOW.isoformat() and row["record_hash"]
    assert mb.track_record(ledger) == {"recorded": 1, "required": 30, "blind": True}
    assert "blind until the registered 30-session evaluation" in mb.render(brief)[1]


def test_legacy_v1_ledger_is_never_modified(tmp_path):
    legacy = tmp_path / "ledger.csv"
    legacy.write_text("day,generated_at,gap_call,lean,score,gap_correct\n2026-10-19,x,UP,UP,2,True\n",
                      encoding="utf-8")
    before = legacy.read_bytes()
    data, intel = setup(tmp_path / "s")
    brief = mb.build(data, intel, TODAY, NOW, legacy, ticks_dir=tmp_path / "none")
    assert mb.record_lean(legacy, TODAY, NOW, brief["session"], brief["lean"]) is False
    assert legacy.read_bytes() == before
    assert "gap_hits" not in brief["track_record"] and brief["track_record"]["recorded"] == 0


def test_candle_labels_are_deterministic():
    assert mb.candle_pattern(100, 110, 90, 100.5) == "DOJI"
    assert mb.candle_pattern(90, 110, 89, 109).startswith("BULL_MARUBOZU")
    assert mb.candle_pattern(98, 100.5, 90, 100) == "HAMMER_SHAPE"
    assert mb.candle_pattern(100, 105, 99, 101, prev=(100, 110, 95, 100)).endswith("INSIDE_DAY")


def test_no_previous_session_is_reported_not_invented(tmp_path):
    (tmp_path / "data").mkdir()
    brief = mb.build(tmp_path / "data", tmp_path / "intel", TODAY, NOW, tmp_path / "l.csv")
    assert brief["status"] == "NO_PREVIOUS_SESSION"
    assert "No previous session" in mb.render(brief)[1]


def _label(headline, key, impact, importance="HIGH", scope="MARKET_WIDE", published=None, at=None):
    at = at or NOW - timedelta(hours=1)
    return {"source": "market_news", "status": "OK", "available_at": at.isoformat(),
            "payload": {"headline": headline, "event_key": key, "nifty_impact": impact, "importance": importance,
                        "scope": scope, "theme": "GLOBAL_MARKETS", "publisher": "X",
                        "published_at": (published or at).isoformat()}}


def test_news_is_deduplicated_weighted_and_old_or_irrelevant_items_are_ignored(tmp_path):
    data, intel = setup(tmp_path)
    folder = intel / "market_news"
    folder.mkdir(parents=True)
    rows = [_label("US stocks rally", "us stocks rally", "POSITIVE"),
            _label("Wall St rallies (repeat)", "us stocks rally", "POSITIVE"),     # same event: once
            _label("Fed signals cuts", "fed signals cuts", "POSITIVE"),
            _label("Crude spikes", "crude spikes", "NEGATIVE", importance="LOW"),
            _label("Cricket result", "cricket", "NEGATIVE", scope="NOT_MARKET"),
            _label("Old war story", "old war", "NEGATIVE", published=NOW - timedelta(days=3))]
    with open(folder / f"{TODAY.isoformat()}.jsonl", "w", encoding="utf-8") as h:
        for r in rows:
            h.write(json.dumps(r) + "\n")
    brief = mb.build(data, intel, TODAY, NOW, tmp_path / "ledger.csv", ticks_dir=tmp_path / "none")
    n = brief["news"]
    assert n["events"] == 3 and n["weight"] == 7.0
    assert round(n["score"], 3) == round((3 + 3 - 1) / 7, 3)
    assert not any(v["cue"].startswith("Overnight") for v in brief["lean"]["votes"])   # 7 < MIN_NEWS_WEIGHT
    ledger = tmp_path / "ledger.csv"
    mb.record_lean(ledger, TODAY, NOW, brief["session"], brief["lean"], n)
    assert mb.ledger_rows(ledger)[0]["news_events"] == "3"
    assert "OVERNIGHT NEWS FOR NIFTY" in mb.render(brief)[1]


def test_fii_dii_section_needs_the_previous_session_to_be_available_and_never_votes(tmp_path):
    data, intel = setup(tmp_path)
    folder = intel / "institutional_flows"
    folder.mkdir(parents=True)

    def row(day, kind, segment, available, **extra):
        p = {"kind": kind, "segment": segment, "session_date": day, "net_amount": extra.pop("net", None), **extra}
        return {"available_at": available, "collection_mode": "LIVE" if available else "BACKFILL", "payload": p}

    rows = [row("2026-10-12", "FII", "NSE_EQ|CASH", None, net=-500.0),
            row("2026-10-12", "FII", "NSE_FO|INDEX_FUTURES", None, total_long_contracts=10, total_short_contracts=90),
            row(PREV.isoformat(), "FII", "NSE_EQ|CASH", (NOW - timedelta(hours=10)).isoformat(), net=-1000.0),
            row(PREV.isoformat(), "DII", "NSE_EQ|CASH", (NOW + timedelta(hours=1)).isoformat(), net=900.0),
            row(PREV.isoformat(), "FII", "NSE_FO|INDEX_FUTURES", (NOW - timedelta(hours=10)).isoformat(),
                total_long_contracts=20, total_short_contracts=80)]
    with open(folder / "2026-10-14.jsonl", "w", encoding="utf-8") as h:
        for r in rows:
            h.write(json.dumps(r) + "\n")
    brief = mb.build(data, intel, TODAY, NOW, tmp_path / "ledger.csv", ticks_dir=tmp_path / "none")
    inst = brief["institutional"]
    assert inst["status"] == "OK" and inst["fii_cash_net"] == -1000.0
    assert inst["dii_cash_net"] is None                     # published after `now`: not used
    assert round(inst["fii_long_share_change"], 2) == 0.10
    assert not any("FII" in v["cue"] for v in brief["lean"]["votes"])
    assert "FII / DII ACTIVITY" in mb.render(brief)[1]


def _globals(gift=None):
    return {"rows": [], "since_nifty_close": {mb.GIFT: gift} if gift else {},
            "since_close_state": {mb.GIFT: {"state": "OK" if gift else "BASE_MISSING", "why": None}}}


def test_rejected_cues_are_shown_as_observations_and_never_vote():
    """Owner decision 2026-10-20: DW1 (option writing) and DW4 (futures quadrant) failed IS."""
    options = {"status": "OK", "net_call_oi_change": 1_000_000, "net_put_oi_change": 9_000_000}
    futures = {"status": "OK", "quadrant": "LONG_BUILDUP"}
    session = {"status": "OK", "close": 22500.0, "close_location": 0.5}
    le = mb.lean(session, options, futures, _globals(), {})
    assert [v["cue"] for v in le["votes"]] == ["Previous close location in range"]
    assert le["score"] == 0 and le["lean"] == "MIXED"
    assert [i["cue"] for i in le["info"]] == ["Futures price/OI build-up", "Option writing (put vs call OI added)"]
    assert all(i["research_status"].startswith("REJECTED") for i in le["info"])
    assert le["info"][1]["observation"] == "ratio +0.80" and le["lean_version"] == mb.LEAN_VERSION


def test_missing_gift_base_or_stale_quote_gives_no_gap_call(tmp_path):
    """19 Oct: no GIFT quote near 16 Oct's close (laptop asleep); the brief said FLAT 'by default'."""
    data, intel = setup(tmp_path)
    path = intel / "global_indices" / f"{PREV.isoformat()}.jsonl"
    path.write_text("", encoding="utf-8")                          # drop the close-time quote
    brief = mb.build(data, intel, TODAY, NOW, tmp_path / "ledger.csv", ticks_dir=tmp_path / "none")
    le = brief["lean"]
    assert le["gap_call"] == "UNAVAILABLE" and le["implied_open"] is None and le["gap_state"] == "BASE_MISSING"
    assert not any(v["cue"].startswith("GIFT") for v in le["votes"])
    subject, body = mb.render(brief)
    assert "gap UNAVAILABLE" in subject and "No gap call or implied open is made" in body
    assert "History of this estimate" not in body       # no accuracy figure beside a missing estimate
    data, intel = setup(tmp_path / "b")
    late = NOW + timedelta(hours=2)                                 # latest quote now 2 h old
    _status(intel, late, {"global_indices": {"at": late.isoformat(), "state": "OK", "reason": None}})
    brief = mb.build(data, intel, TODAY, late, tmp_path / "l2.csv", ticks_dir=tmp_path / "none")
    assert brief["lean"]["gap_call"] == "UNAVAILABLE" and brief["lean"]["gap_state"] == "STALE"
    _status(intel, late, {}, state="STOPPED")                       # stale AND collector down: say why
    brief = mb.build(data, intel, TODAY, late, tmp_path / "l3.csv", ticks_dir=tmp_path / "none")
    assert brief["lean"]["gap_state"] == "SOURCES_DOWN"


def _status(intel, updated, sources, state="RUNNING"):
    intel.mkdir(parents=True, exist_ok=True)
    (intel / "collector_status.json").write_text(json.dumps(
        {"state": state, "updated_at": updated.isoformat(), "sources": sources}), encoding="utf-8")


def test_source_states_are_reported_apart_from_the_lean(tmp_path):
    data, intel = setup(tmp_path)
    base = mb.build(data, intel, TODAY, NOW, tmp_path / "l.csv", ticks_dir=tmp_path / "none")
    assert base["health"]["overall"] == "SOURCES_DOWN"              # no collector status at all
    ok = {"at": (NOW - timedelta(minutes=2)).isoformat(), "state": "OK", "reason": None}
    _status(intel, NOW - timedelta(seconds=30), {
        "global_indices": {"at": ok["at"], "state": "UNAVAILABLE", "reason": "HTTP_401_TOKEN"},
        "mcx_crude": dict(ok), "news_upstox": dict(ok), "institutional_flows": dict(ok), "market_news": dict(ok),
        "public_news_feeds": {"at": (NOW - timedelta(hours=3)).isoformat(), "state": "OK", "reason": None}})
    brief = mb.build(data, intel, TODAY, NOW, tmp_path / "l2.csv", ticks_dir=tmp_path / "none")
    h = brief["health"]
    assert h["overall"] == "AUTH_REQUIRED" and h["sources"]["global_indices"]["state"] == "AUTH_REQUIRED"
    assert h["sources"]["public_news_feeds"]["state"] == "STALE" and h["sources"]["mcx_crude"]["state"] == "OK"
    assert brief["lean"]["score"] == base["lean"]["score"]           # operational state never votes
    assert brief["lean"]["gap_call"] == "UP"                         # stored fresh GIFT is still used
    subject, body = mb.render(brief)
    assert subject.startswith("[AUTH REQUIRED]") and "Renew the Upstox token" in body
    _status(intel, NOW - timedelta(minutes=20), {})                  # collector heartbeat stale
    assert mb.source_health(intel, NOW)["overall"] == "SOURCES_DOWN"


def test_gift_missing_under_an_auth_failure_says_so_and_abstention_is_recorded(tmp_path):
    data, intel = setup(tmp_path)
    (intel / "global_indices" / f"{TODAY.isoformat()}.jsonl").write_text("", encoding="utf-8")
    _status(intel, NOW, {"global_indices": {"at": NOW.isoformat(), "state": "UNAVAILABLE",
                                            "reason": "HTTP_401_TOKEN"}})
    ledger = tmp_path / "ledger.csv"
    brief = mb.build(data, intel, TODAY, NOW, ledger, ticks_dir=tmp_path / "none")
    assert brief["lean"]["gap_call"] == "UNAVAILABLE" and brief["lean"]["gap_state"] == "AUTH_REQUIRED"
    mb.record_lean(ledger, TODAY, NOW, brief["session"], brief["lean"], brief["news"], brief["health"])
    row = mb.ledger_rows(ledger)[0]
    assert row["lean_version"] == mb.LEAN_VERSION and row["gap_state"] == "AUTH_REQUIRED"
    assert row["sources_state"] == "AUTH_REQUIRED"
    # The abstention is in the cohort as UNAVAILABLE; the registered evaluation counts it
    # as an abstention, never as a hit or a miss (pre-registration, 2026-10-21).
    assert row["gap_call"] == "UNAVAILABLE" and row["implied_open"] == ""


def _quote_rows(intel, day, rows):
    folder = intel / "global_indices"
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / f"{day.isoformat()}.jsonl", "a", encoding="utf-8") as h:
        for r in rows:
            h.write(json.dumps(r) + "\n")


def test_quote_time_after_receipt_or_weekend_asia_is_invalid_and_never_votes(tmp_path):
    """CM02/CM08: consumer-side validation of provider timestamps."""
    data, intel = setup(tmp_path)
    # GIFT: newest receipt at 09:01 claims a 09:05 trade; brief at 09:10. Provider time
    # 4 min after our own receipt is inconsistent (not merely future).
    _quote_rows(intel, TODAY, [_quote(mb.GIFT, 22700.0, 60.0, NOW + timedelta(minutes=5),
                                      NOW + timedelta(minutes=1))])
    sat = datetime(2026, 10, 10, 8, 40, tzinfo=IST)                 # a Saturday
    _quote_rows(intel, TODAY, [_quote("GLOBAL_INDEX|^N225", 39000.0, 400.0, sat, NOW - timedelta(minutes=1))])
    brief = mb.build(data, intel, TODAY, NOW + timedelta(minutes=10), tmp_path / "l.csv", ticks_dir=tmp_path / "none")
    rows = {r["key"]: r for r in brief["globals"]["rows"]}
    assert rows["GLOBAL_INDEX|^N225"]["status"] == "INVALID"
    assert brief["globals"]["since_close_state"][mb.GIFT]["state"] == "INVALID"
    assert brief["lean"]["gap_call"] == "UNAVAILABLE"
    assert not any(v["cue"].startswith(("GIFT", "Asia")) for v in brief["lean"]["votes"])
    assert "INVALID quote" in mb.render(brief)[1]


def test_live_same_day_asia_quote_still_votes(tmp_path):
    g = {"since_nifty_close": {}, "rows": [{"key": "GLOBAL_INDEX|^HSI", "status": "LIVE",
                                            "traded_today": True, "change_pct": 1.0}]}
    assert [v["cue"] for v in mb.lean({}, {}, {}, g, {})["votes"]] == ["Asia now (Nikkei/Hang Seng)"]


def test_future_collector_timestamps_are_not_fresh(tmp_path):
    intel = tmp_path / "intel"
    _status(intel, NOW + timedelta(minutes=10), {})
    assert mb.source_health(intel, NOW)["overall"] == "SOURCES_DOWN"
    _status(intel, NOW, {"global_indices": {"at": (NOW + timedelta(hours=1)).isoformat(), "state": "OK"}})
    assert mb.source_health(intel, NOW)["sources"]["global_indices"]["state"] == "UNAVAILABLE"


def test_incomplete_live_session_uses_complete_history_store_bars(tmp_path, monkeypatch):
    """16 Oct: the laptop slept at 14:44, the live file ended at 14:40 and its 'close' was 50 pts low."""
    day = date(2026, 10, 16)
    folder = tmp_path / "data" / day.isoformat()
    folder.mkdir(parents=True)
    _bars(folder, day, 23000.0, 1.0)
    rows = list(csv.reader(open(folder / "candles_5m.csv", encoding="utf-8")))
    with open(folder / "candles_5m.csv", "w", newline="", encoding="utf-8") as h:
        csv.writer(h).writerows(rows[:1 + 66])                   # 09:15 .. 14:40 only
    history = tmp_path / "history" / "index"
    monkeypatch.setattr(mb, "HISTORY_INDEX", history)
    assert mb.session_section(folder, day)["bars_source"] == "LIVE_INCOMPLETE"
    history.mkdir(parents=True)
    with open(history / "NIFTY_5m_2026-10.csv", "w", newline="", encoding="utf-8") as h:
        w = csv.writer(h)
        w.writerow(["timestamp", "open", "high", "low", "close"])
        t = datetime(2026, 10, 16, 9, 15, tzinfo=IST)
        for i in range(75):
            w.writerow([t.isoformat(), 23000 + i, 23003 + i, 22998 + i, 23001 + i + (50 if i == 74 else 0)])
            t += timedelta(minutes=5)
    s = mb.session_section(folder, day)
    assert s["bars_source"] == "HISTORY_STORE" and s["close"] == 23125.0      # official 15:25 close, not 14:40's
    assert s["last_hour"] is not None
    assert mb.daily_bars(folder)["2026-10-16"][3] == 23125.0                   # ledger scoring uses it too
