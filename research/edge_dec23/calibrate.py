"""What four real sessions of NIFTY option prints say about the pricing model.

Uses 1-minute option prints for 17 Oct 2019, 4 Jun 2020, 7 Jul 2020 and 4 Jun 2021. Option
bars are stamped with their START, index bars with their END; the offset is checked, not
assumed. Four days calibrate and stress a model. They cannot test a strategy.

    python -m research.edge_dec23.calibrate <checkout> <index.npz>
"""

import re
import sys
from datetime import date
from pathlib import Path

import numpy as np

from research.edge_dec23 import model
from research.edge_dec23.data import MINUTES

DAYS = {"20191017": ("2017/NSE_OPT_1MIN_20191017", {"19O24": "20191024", "19OCT": "20191031"}),
        "20200604": ("2020/NSE_OPT_1MIN_20200604", {"20611": "20200611", "20618": "20200618"}),
        "20200707": ("2020/NSE_OPT_1MIN_20200707", {"20709": "20200709", "20716": "20200716"}),
        "20210604": ("2021/NSE_OPT_1MIN_20210604", {"21610": "20210610", "21617": "20210617"})}
NAME = re.compile(r"^NIFTY(\d\d(?:[A-Z]{3}|[1-9OND]\d\d))(\d+)(CE|PE)\.csv$")


def option_slot(clock):
    """Options stamp the START of the minute: 09:15 -> 0."""
    return int(clock[:2]) * 60 + int(clock[3:5]) - 555


def read_chain(folder, code):
    chain = {}
    for path in Path(folder).glob(f"NIFTY{code}*.csv"):
        m = NAME.match(path.name)
        if not m or m.group(1) != code:
            continue
        table = np.full((MINUTES, 5), np.nan)
        for line in path.read_text().splitlines():
            p = line.split(",")
            i = option_slot(p[1])
            if 0 <= i < MINUTES:
                table[i] = [float(x) for x in p[2:7]]
        chain[int(m.group(2)), m.group(3)] = table
    return chain


def day_gap(a, b):
    d = [date(int(x[:4]), int(x[4:6]), int(x[6:])) for x in (a, b)]
    return (d[1] - d[0]).days


def main():
    root, z = Path(sys.argv[1]), np.load(sys.argv[2])
    dates = list(z["dates"])
    for day, (folder, expiries) in DAYS.items():
        k = dates.index(day)
        spot, vix = z["NIFTY"][k, :, 3], z["INDIAVIX"][k, :, 3]
        for code, expiry in expiries.items():
            chain = read_chain(root / folder, code)
            sessions = dates.index(expiry) - k
            grid = [14, 44, 104, 164, 224, 284, 344, 364]
            print(f"\n{day} expiry {expiry} ({sessions} sessions, {day_gap(day, expiry)} days), "
                  f"{len(chain)} contracts")
            # timestamp check: synthetic forward changes against index changes at several lags
            atm = int(round(np.nanmedian(spot) / 50) * 50)
            if (atm, "CE") in chain and (atm, "PE") in chain:
                fwd = chain[atm, "CE"][:, 3] - chain[atm, "PE"][:, 3]
                r = []
                for lag in (-1, 0, 1):
                    a, b = np.diff(fwd), np.diff(np.roll(spot, lag))
                    ok = np.isfinite(a) & np.isfinite(b)
                    ok[:3] = ok[-3:] = False
                    r.append(np.corrcoef(a[ok], b[ok])[0, 1])
                print("  corr(synthetic forward, index shifted -1/0/+1):", np.round(r, 2))
            rows = []
            for i in grid:
                strike = int(round(spot[i] / 50) * 50)
                ce, pe = (chain.get((strike, t)) for t in ("CE", "PE"))
                if ce is None or pe is None:
                    continue
                out = [i, spot[i], vix[i], ce[i, 3], pe[i, 3]]
                fwd = strike + ce[i, 3] - pe[i, 3]
                for clock in (model.SESSION, model.CALENDAR):
                    t = model.years_left(clock, i, sessions, day_gap(day, expiry))
                    straddle_iv = [float(model.implied_vol(np.array(p[i, 3]), fwd, strike, t, c, rate=0.0,
                                                           carry=0.0)) for p, c in ((ce, True), (pe, False))]
                    out.append(np.mean(straddle_iv) * 100)
                rows.append(out)
            for r in rows:
                print("  slot %3d spot %8.1f vix %5.2f CE %6.1f PE %6.1f  IV session %5.2f calendar %5.2f"
                      "  ratio %.2f %.2f" % (*r, r[5] / r[2], r[6] / r[2]))
            # Roll (1984) effective spread from close-to-close bounces, delta-hedged with the index
            est = []
            for (strike, kind), t in chain.items():
                if abs(strike - atm) > 100 or np.isfinite(t[:, 3]).sum() < 300:
                    continue
                y, x = np.diff(t[:, 3]), np.diff(spot)
                ok = np.isfinite(x) & np.isfinite(y)
                y, x = y[ok], x[ok]
                e = y - np.polyval(np.polyfit(x, y, 1), x)
                cov = np.cov(e[1:], e[:-1])[0, 1]
                est.append((np.sqrt(-cov) if cov < 0 else 0.0, np.nanmedian(t[:, 3])))
            if est:
                e = np.array(est)
                print("  Roll half-spread, median of near-ATM contracts: Rs %.2f on premium %.0f (%.2f%%)"
                      % (np.median(e[:, 0]), np.median(e[:, 1]), 100 * np.median(e[:, 0] / e[:, 1])))


if __name__ == "__main__":
    main()
