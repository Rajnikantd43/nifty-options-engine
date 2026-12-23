"""NA1, the frozen next test: docs/EDGE_NA1_PROTOCOL.md. Offline; reads files only.

    python -m research.edge_dec23.na1 <history folder>              stage A (index)
    python -m research.edge_dec23.na1 <history folder> --stage-b    real option prints, after A passes

Tested on SYNTHETIC fixtures only. It has not been run on market data.
"""

import csv
import hashlib
import json
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np

from research.edge_dec23 import registration, stats
from research.edge_dec23.model import net_rupees

PROTOCOL = "NA1"
DOC = registration.ROOT / "docs" / "EDGE_NA1_PROTOCOL.md"
STAGE_A = ("2022-01-03", "2026-10-09")
STAGE_B = ("2024-10-01", "2026-10-09")
RESERVED_FROM = "2026-10-12"
LOOKBACK, LOT, LOSS_STOP, REFERENCE = 14, 65, 3_000.0, 25_000.0
MIN_TRADES_A, MIN_POINTS_A = 500, 11.4
MIN_PRICED_B, MIN_COVERAGE_B = 200, 0.90


def clocks(first, last, step):
    t, end = datetime.strptime(first, "%H:%M"), datetime.strptime(last, "%H:%M")
    while t <= end:
        yield t.strftime("%H:%M")
        t += timedelta(minutes=step)


HALF_HOURS = tuple(clocks("10:00", "15:00", 30))
TIME_EXIT = "15:10"


def bar_closing_at(clock):
    """Upstox stamps a bar with its START, so the bar that closes at 10:00 is the 09:55 bar."""
    return (datetime.strptime(clock, "%H:%M") - timedelta(minutes=5)).strftime("%H:%M")


def read_index(folder, last=STAGE_A[1]):
    """{day: {start clock: (open, close)}}. Reserved forward sessions are never returned."""
    days = {}
    for path in sorted(Path(folder, "index").glob("NIFTY_5m_*.csv")):
        with open(path, encoding="utf-8") as handle:
            for r in csv.DictReader(handle):
                day, clock = r["timestamp"][:10], r["timestamp"][11:16]
                if day <= last and "09:15" <= clock <= "15:25":
                    days.setdefault(day, {})[clock] = (float(r["open"]), float(r["close"]))
    return days


def trades(days, span):
    """Index-side trades. Sessions with a missing decision bar or 09:15 bar are skipped."""
    if span[1] >= RESERVED_FROM:
        raise ValueError("reserved forward period")
    names, out = sorted(days), []

    def at(day, clock):
        bar = days[day].get(bar_closing_at(clock))
        return None if bar is None else bar[1]

    for k in range(LOOKBACK, len(names)):
        day = names[k]
        if not span[0] <= day <= span[1] or "09:15" not in days[day]:
            continue
        opened = days[day]["09:15"][0]
        previous = days[names[k - 1]][max(days[names[k - 1]])][1]
        top, bottom, position = max(opened, previous), min(opened, previous), None
        for clock in HALF_HOURS:
            past = [abs(at(d, clock) / days[d]["09:15"][0] - 1) for d in names[k - LOOKBACK:k]
                    if "09:15" in days[d] and at(d, clock) is not None]
            price = at(day, clock)
            if len(past) < LOOKBACK or price is None:
                if position is None:
                    break                                   # cannot say this is the first signal
                continue
            s = sum(past) / LOOKBACK
            side = 1 if price > top * (1 + s) else -1 if price < bottom * (1 - s) else 0
            if position is None and side and clock != "15:00":
                position = dict(day=day, side=side, decided=clock, spot=price, exit=TIME_EXIT)
            elif position is not None and side != position["side"]:
                position["exit"] = clock
                break
        if position is None:
            continue
        a, b = days[day].get(position["decided"]), days[day].get(position["exit"])
        if a is None or b is None:                          # no bar to fill in
            continue
        position["points"] = (b[0] - a[0]) * position["side"] * REFERENCE / position["spot"]
        out.append(position)
    return out


class Options:
    """Expired-contract candles written by research/download_history.py."""

    def __init__(self, folder):
        self.root, self.cache = Path(folder, "options"), {}
        self.expiries = sorted(json.loads((self.root / "expiries.json").read_text(encoding="utf-8")))

    def expiry(self, day):
        floor = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
        return next((e for e in self.expiries if e >= floor), None)

    def bars(self, expiry, kind, strike, day):
        key = (expiry, kind, strike)
        if key not in self.cache:
            path, table = self.root / str(expiry) / f"{kind}_{strike}.csv", {}
            if path.exists():
                with open(path, encoding="utf-8") as handle:
                    for r in csv.DictReader(handle):
                        if float(r["volume"] or 0) > 0:
                            table[r["timestamp"][:16].replace(" ", "T")] = (float(r["open"]), float(r["close"]))
            self.cache[key] = table
        return {k[11:]: v for k, v in self.cache[key].items() if k[:10] == day}


def price(trade, options, side, spread=1.0):
    """Net rupees for one lot from real prints, or None when entry or exit has no print."""
    strike = int(np.floor(trade["spot"] / 50 + 0.5) * 50)
    bars = options.bars(options.expiry(trade["day"]), "CE" if side > 0 else "PE", strike, trade["day"])
    if trade["decided"] not in bars:
        return None
    entry, leave = bars[trade["decided"]][0], trade["exit"]
    for clock in clocks(trade["decided"], TIME_EXIT, 5):
        if clock >= trade["exit"]:
            break
        if clock in bars and (bars[clock][1] - entry) * LOT <= -LOSS_STOP:
            following = datetime.strptime(clock, "%H:%M") + timedelta(minutes=5)
            leave = following.strftime("%H:%M")
            break
    return None if leave not in bars else float(net_rupees(entry, bars[leave][0], LOT, spread))


def summarise(values, days):
    return stats.block_bootstrap(np.array(values, float), [d.replace("-", "") for d in days])


def stage_a(days):
    t = trades(days, STAGE_A)
    s = summarise([x["points"] for x in t], [x["day"] for x in t])
    ok = len(t) >= MIN_TRADES_A and s["lower95"] > 0 and s["mean"] >= MIN_POINTS_A
    status = "PASS" if ok else "INCONCLUSIVE" if len(t) < MIN_TRADES_A else "FAIL"
    return dict(stage="A", trades=len(t), points=s, verdict=status)


def stage_b(days, options):
    t = trades(days, STAGE_B)
    rows = [(x["day"], price(x, options, x["side"]), price(x, options, x["side"], 2.0),
             price(x, options, -x["side"])) for x in t]
    good = [r for r in rows if r[1] is not None]
    paired = [r[1] - r[3] for r in good if r[3] is not None]
    coverage = len(good) / len(t) if t else 0.0
    s = summarise([r[1] for r in good], [r[0] for r in good])
    double = float(np.mean([r[2] for r in good])) if good else float("nan")
    opposite = float(np.mean(paired)) if paired else float("nan")
    enough = len(good) >= MIN_PRICED_B and coverage >= MIN_COVERAGE_B
    ok = enough and s["mean"] > 0 and double > 0 and opposite > 0
    return dict(stage="B", trades=len(t), priced=len(good), coverage=coverage, net=s, net_spread_2x=double,
                better_than_opposite=opposite,
                verdict="PASS" if ok else "FAIL" if enough else "INCONCLUSIVE")


def fingerprint():
    files = [Path(__file__), Path(__file__).with_name("stats.py"), Path(__file__).with_name("model.py")]
    return hashlib.sha256(b"".join(f.read_bytes().replace(b"\r\n", b"\n") for f in files)).hexdigest()


def protocol_hash():
    return hashlib.sha256(DOC.read_text(encoding="utf-8").replace("\r\n", "\n").encode()).hexdigest()


def main(argv):
    if protocol_hash() not in registration.LOG.read_text(encoding="utf-8"):
        raise SystemExit("PROTOCOL CHANGED: docs/EDGE_NA1_PROTOCOL.md no longer matches REGISTRATION.txt")
    folder, code = Path(argv[0]), fingerprint()
    ledger = folder / "assessments" / "na1_ledger.jsonl"
    past = [json.loads(x) for x in ledger.read_text(encoding="utf-8").splitlines()] if ledger.exists() else []
    if "--stage-b" in argv:
        if not any(p["stage"] == "A" and p["verdict"] == "PASS" and p["code"] == code for p in past):
            raise SystemExit("Stage A has no recorded PASS with this code; stage B stays closed")
        result = stage_b(read_index(folder), Options(folder))
    else:
        result = stage_a(read_index(folder))
    result.update(protocol=PROTOCOL, code=code, attempt=1 + sum(p["stage"] == result["stage"] for p in past),
                  at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    ledger.parent.mkdir(parents=True, exist_ok=True)
    with open(ledger, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(result) + "\n")
    print(json.dumps(result, indent=1))
    return result


if __name__ == "__main__":
    main(sys.argv[1:])
