"""Load and validate the public 1-minute index files, without looking at any trading outcome.

Source (see docs/EDGE_RESEARCH_DEC23.md for provenance): github.com/aeron7/
nifty-banknifty-intraday-data. The repository states no licence, so the files are used
locally for research and never copied here.

Index files stamp a bar with its END (the first regular bar is 09:16). Everything below uses
"minute m closed" = index m - 1 for m = 1..375, so index 0 is the bar 09:15-09:16.
Missing minutes stay NaN. Nothing is filled or interpolated.

    python -m research.edge_dec23.data <checkout> <out.npz>
"""

import hashlib
import json
import sys
from datetime import date, timedelta
from pathlib import Path

import numpy as np

MINUTES = 375                       # 09:15 .. 15:30
OPEN_MIN = 9 * 60 + 15
SYMBOLS = ("NIFTY", "INDIAVIX", "BANKNIFTY", "NIFTY_F1")
MAX_MISSING = 15                    # a usable session has at least 360 of 375 minutes


def slot(clock):
    """Index of the bar that has just CLOSED at `clock` ("HH:MM"); "09:16" -> 0."""
    return int(clock[:2]) * 60 + int(clock[3:5]) - OPEN_MIN - 1


def parse(lines):
    """Yield (yyyymmdd, slot, o, h, l, c) for regular-session, well-formed rows."""
    for line in lines:
        p = line.strip().split(",")
        if len(p) < 7 or len(p[1]) != 8:
            continue
        try:
            i = slot(p[2])
            o, h, low, c = (float(x) for x in p[3:7])
        except ValueError:
            continue
        if 0 <= i < MINUTES:
            yield p[1], i, o, h, low, c


def valid_bar(o, h, low, c):
    return low > 0 and low <= min(o, c) and h >= max(o, c)


def load_symbol(root, symbol):
    """({day: (375, 4) array}, statistics). Conflicting duplicate minutes become NaN."""
    days, stats = {}, dict(files=0, rows=0, invalid=0, duplicate_same=0, duplicate_conflict=0)
    digest = hashlib.sha256()
    conflicts = set()
    for path in sorted(Path(root).rglob(f"{symbol}.txt")):
        if ".git" in path.parts:
            continue
        raw = path.read_bytes()
        digest.update(hashlib.sha256(raw).digest())
        stats["files"] += 1
        for day, i, o, h, low, c in parse(raw.decode("latin-1").splitlines()):
            stats["rows"] += 1
            if not valid_bar(o, h, low, c):
                stats["invalid"] += 1
                continue
            table = days.setdefault(day, np.full((MINUTES, 4), np.nan))
            bar = (o, h, low, c)
            if np.isfinite(table[i, 0]):
                if np.allclose(table[i], bar, atol=0.011):
                    stats["duplicate_same"] += 1
                else:
                    stats["duplicate_conflict"] += 1
                    conflicts.add((day, i))
                continue
            table[i] = bar
    for day, i in conflicts:
        days[day][i] = np.nan
    stats["sha256_of_file_hashes"] = digest.hexdigest()
    return days, stats


def build(root):
    raw = {s: load_symbol(root, s) for s in SYMBOLS}
    dates = sorted(raw["NIFTY"][0])
    out = {"dates": np.array(dates)}
    for s in SYMBOLS:
        blank = np.full((MINUTES, 4), np.nan)
        out[s] = np.stack([raw[s][0].get(d, blank) for d in dates])
    return out, {s: raw[s][1] for s in SYMBOLS}


def usable(data):
    """Sessions good enough to trade on: enough NIFTY and VIX minutes, plausible levels."""
    n, v = data["NIFTY"][:, :, 3], data["INDIAVIX"][:, :, 3]
    enough = (np.isnan(n).sum(1) <= MAX_MISSING) & (np.isnan(v).sum(1) <= 60)
    with np.errstate(all="ignore"):
        jump = np.nanmax(np.abs(np.diff(np.log(n), axis=1)), axis=1)
        vix_ok = (np.nanmin(v, 1) > 5) & (np.nanmax(v, 1) < 100)
    return enough & vix_ok & (np.nan_to_num(jump, nan=1.0) < 0.03)


def expiry_flags(dates, weekly_from="20190201"):
    """NIFTY option expiry sessions over 2011-2023: last trading Thursday (or the session
    before a Thursday holiday) of the month, and of every week from Feb 2019."""
    days = [date(int(d[:4]), int(d[4:6]), int(d[6:])) for d in dates]
    trading = set(days)
    first, last = days[0], days[-1]
    flags, thursday = set(), first + timedelta(days=(3 - first.weekday()) % 7)
    while thursday <= last:
        monthly = (thursday + timedelta(days=7)).month != thursday.month
        if monthly or thursday.strftime("%Y%m%d") >= weekly_from:
            d = thursday
            while d not in trading and d > thursday - timedelta(days=4):
                d -= timedelta(days=1)
            if d in trading:
                flags.add(d)
        thursday += timedelta(days=7)
    return np.array([d in flags for d in days])


def main():
    root, out = sys.argv[1], sys.argv[2]
    data, stats = build(root)
    np.savez_compressed(out, **data)
    ok = usable(data)
    print(json.dumps(stats, indent=1))
    years = np.array([d[:4] for d in data["dates"]])
    for y in sorted(set(years)):
        k = years == y
        full = {s: int((np.isnan(data[s][k][:, :, 3]).sum(1) <= MAX_MISSING).sum()) for s in SYMBOLS}
        print(y, "days", int(k.sum()), "usable", int(ok[k].sum()), "near-complete", full)


if __name__ == "__main__":
    main()
