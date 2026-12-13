"""Replay the P0 candle-quality gate (app/market_data/candle_quality.assess) over recorded sessions.

Inputs per session (read-only): data/<day>/candles_1m.csv and candles_5m.csv (recorded live bars with
tick counts), data/<day>/signals.csv (the decision actually taken), and the feed's real (re)connection
times from logs/app.log ("Market feed V3 connected").

Limitation, stated rather than hidden: per-tick timestamps were not stored, so the inner-silence check
cannot be replayed. Each recorded 5m bar is given full tick coverage (first tick at the open, last tick
1 s before the close, no silence). That makes the replay MORE lenient than production, never stricter.
"""
import csv
import re
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

from app.market_data.candle_quality import assess
from app.market_data.models import Candle

IST = timezone(timedelta(hours=5, minutes=30))
KEY = "NSE_INDEX|Nifty 50"
STALE = 20.0


def _candles(path, interval, day):
    out = {}
    if not path.exists():
        return out
    with open(path, newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            if r.get("instrument_key") != KEY or r.get("interval_minutes") != str(interval) or r["timestamp"][:10] != day:
                continue
            start = datetime.fromisoformat(r["timestamp"])
            if start in out:
                continue                                 # first record wins, as in the monitor
            out[start] = Candle(instrument_key=KEY, start=start, interval_minutes=interval,
                                open=float(r["open"]), high=float(r["high"]), low=float(r["low"]),
                                close=float(r["close"]), volume=0, turnover=0.0,
                                tick_count=int(float(r.get("tick_count") or 0)), closed=r.get("closed") == "true")
    return out


def connects(log_path, day):
    pattern = re.compile(rf"^{day} (\d\d:\d\d:\d\d),\d+ .*Market feed V3 connected")
    times = []
    with open(log_path, encoding="utf-8", errors="replace") as f:
        for line in f:
            m = pattern.match(line)
            if m:
                times.append(datetime.combine(date.fromisoformat(day), time.fromisoformat(m.group(1)), IST))
    return sorted(times)


def replay_day(data_dir, log_path, day):
    folder = Path(data_dir) / day
    fives, minutes = _candles(folder / "candles_5m.csv", 5, day), _candles(folder / "candles_1m.csv", 1, day)
    decisions = {}
    if (folder / "signals.csv").exists():
        with open(folder / "signals.csv", newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                decisions[r.get("candle_start", "")[:16]] = (r.get("candidate", ""), r.get("final_decision", ""))
    links = connects(log_path, day)
    live_since = links[0] if links else None
    slots = []
    for i in range(72):
        start = datetime.combine(date.fromisoformat(day), time(9, 15), IST) + timedelta(minutes=5 * i)
        end = start + timedelta(minutes=5)
        bar = fives.get(start)
        if bar is None:
            continue                                     # no bar: the engine had nothing to decide on
        connected = max((t for t in links if t <= end), default=None)
        reasons = assess(bar, list(minutes.values()), (start, end - timedelta(seconds=1), 0.0),
                         connected_since=connected, live_since=live_since, interval_minutes=5,
                         max_silence_seconds=STALE)
        candidate, final = decisions.get(start.strftime("%Y-%m-%dT%H:%M"), ("", ""))
        slots.append({"slot": start.strftime("%H:%M"), "blocked": bool(reasons), "reasons": list(reasons),
                      "candidate": candidate, "final_decision": final})
    blocked = [s for s in slots if s["blocked"]]
    return {"day": day, "bars": len(slots), "blocked": len(blocked), "passed": len(slots) - len(blocked),
            "reconnects_in_session": sum(1 for t in links if t.time() > time(9, 15)),
            "blocked_slots": blocked,
            # Entries the gate would have refused (the engine actually opened a paper trade on these bars).
            "entries_refused": [s for s in blocked if s["final_decision"] in ("BUY_CALL_ALERT", "BUY_PUT_ALERT")],
            # Candidates already blocked by another gate: no decision change.
            "candidates_already_blocked": [s for s in blocked if s["final_decision"] == "SIGNAL_BLOCKED"],
            # Exits on gated bars are NOT affected: the exit path never reads the health gate.
            "exits_unaffected": [s for s in blocked if s["final_decision"] == "EXIT_ALERT"]}
