"""Run the registered tests. In-sample first; out-of-sample only for a recorded IS PASS.

    python -m research.edge_dec23.run <index.npz> <output folder>
    python -m research.edge_dec23.run <index.npz> <output folder> --oos H1

Every run is appended to <output folder>/ledger.jsonl with the registration and code hashes.
"""

import hashlib
import json
import sys
from dataclasses import asdict, replace
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from research.edge_dec23 import model, registration, stats
from research.edge_dec23.signals import RULES, Entries, Market
from research.edge_dec23.simulate import LOSS_STOP, Setting, simulate

IS = ("20110201", "20181231")
OOS = ("20190101", "20230228")
MIN_TRADES = {"H6": 80}
RANDOM_DRAWS, POOL = 2_000, 300
BASE = Setting()
SENSITIVITIES = {
    "spread_2x": replace(BASE, spread=2.0), "delay_5min": replace(BASE, delay=5),
    "calendar_clock": replace(BASE, clock=model.CALENDAR), "iv_1.0x_vix": replace(BASE, iv_ratio=1.0),
    "no_loss_stop": replace(BASE, stop=None), "exit_iv_minus_1pt": replace(BASE, iv_exit_points=-1.0),
    "calendar_clock_iv_1.0x": replace(BASE, clock=model.CALENDAR, iv_ratio=1.0)}


def window(m, e, span):
    inside = (m.dates[e.row] >= span[0]) & (m.dates[np.minimum(e.row + e.hold, len(m) - 1)] <= span[1])
    return Entries(e.row[inside], e.decision[inside], e.exit[inside], e.direction[inside], e.hold)


def breakeven_spread(m, e):
    """Spread multiple at which the mean net is zero (0 when it loses even with no spread)."""
    mean = lambda k: np.nanmean(simulate(m, e, replace(BASE, spread=k))["net"])   # noqa: E731
    if mean(0.0) <= 0:
        return 0.0
    lo, hi = 0.0, 40.0
    for _ in range(25):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if mean(mid) > 0 else (lo, mid)
    return lo


def random_entries(m, e, span, seed=stats.SEED):
    """Means of RANDOM_DRAWS random portfolios with the same clock times and holding rule.

    For each distinct (decision, exit) pair a pool of random sessions in the window is priced;
    directional rules get a random direction, H4 keeps both legs and H6 keeps the call.
    """
    rng = np.random.default_rng(seed)
    allowed = np.flatnonzero(m.ok & (m.dates >= span[0]) & (m.dates <= span[1]))
    if e.hold:
        allowed = allowed[[a + e.hold < len(m) and m.ok[a:a + e.hold + 1].all()
                           and m.dates[a + e.hold] <= span[1] for a in allowed]]
    pairs, count = np.unique(np.c_[e.decision, e.exit], axis=0, return_counts=True)
    total = np.zeros(RANDOM_DRAWS)
    for (dec, ext), n in zip(pairs, count):
        rows = rng.choice(allowed, min(len(allowed), max(POOL, n)), replace=False)
        if e.hold:
            side = np.ones(len(rows), int)
        elif (e.direction == 0).all():
            side = np.zeros(len(rows), int)
        else:
            side = rng.choice([-1, 1], len(rows))
        net = simulate(m, Entries(rows, np.full(len(rows), dec), np.full(len(rows), ext), side, e.hold))["net"]
        net = net[np.isfinite(net)]
        total += rng.choice(net, (RANDOM_DRAWS, n)).sum(1)
    return total / count.sum()


def evaluate(m, name, span):
    e = window(m, RULES[name](m), span)
    r = simulate(m, e)
    good = r["priced"]
    dates, net = m.dates[e.row][good], r["net"][good]
    out = dict(name=name, trades=int(good.sum()), unpriced=int((~good).sum()),
               **stats.block_bootstrap(net, dates))
    out["sd"] = float(net.std(ddof=1))
    out["R"] = out["mean"] / LOSS_STOP
    out["win_rate"] = float((net > 0).mean())
    out["total"], out["max_drawdown"] = float(net.sum()), stats.max_drawdown(net)
    out["stopped"] = float(r["stopped"][good].mean())
    out["premium_median"] = float(np.median(r["premium"][good]))
    out["share_over_30000"] = float((r["premium"][good] > 30_000).mean())
    out["points"] = {k: v for k, v in stats.block_bootstrap(r["points"][good], dates).items() if k != "weeks"}
    years = np.array([d[:4] for d in dates])
    out["by_year"] = {y: [int((years == y).sum()), float(net[years == y].mean())] for y in sorted(set(years))}
    out["sensitivity"] = {k: float(np.nanmean(simulate(m, e, s)["net"])) for k, s in SENSITIVITIES.items()}
    out["breakeven_spread_multiple"] = breakeven_spread(m, e)
    rnd = random_entries(m, e, span)
    out["random_mean"], out["random_p95"] = float(rnd.mean()), float(np.percentile(rnd, 95))
    return out


def decide_is(results):
    for r, p in zip(results, stats.holm([r["p"] for r in results])):
        r["p_holm"] = float(p)
        checks = {"min_trades": r["trades"] >= MIN_TRADES.get(r["name"], 100), "holm": p < 0.05,
                  "spread_2x": r["sensitivity"]["spread_2x"] > 0, "delay": r["sensitivity"]["delay_5min"] > 0,
                  "beats_random": r["mean"] > r["random_p95"],
                  "years": sum(v[1] > 0 for v in r["by_year"].values()) >= 5}
        r["checks"], r["verdict"] = {k: bool(v) for k, v in checks.items()}, \
            "PASS" if all(checks.values()) else "FAIL"
    return results


def decide_oos(r):
    r["verdict"] = "PASS" if (r["lower95"] > 0 and r["sensitivity"]["spread_2x"] > 0
                              and r["sensitivity"]["delay_5min"] > 0) else "FAIL"
    return r


def code_hash():
    files = sorted(Path(__file__).parent.glob("*.py"))
    return hashlib.sha256(b"".join(f.read_bytes() for f in files)).hexdigest()


def main(argv):
    registration.check()
    source, folder = Path(argv[0]), Path(argv[1])
    folder.mkdir(parents=True, exist_ok=True)
    ledger = folder / "ledger.jsonl"
    m = Market(np.load(source))
    stamp = dict(at=datetime.now(timezone.utc).isoformat(timespec="seconds"), code=code_hash(),
                 registration=registration.registered_hash(), setting=asdict(BASE),
                 data=hashlib.sha256(source.read_bytes()).hexdigest())
    if "--oos" in argv:
        name = argv[argv.index("--oos") + 1]
        past = [json.loads(x) for x in ledger.read_text().splitlines()] if ledger.exists() else []
        if not any(r["name"] == name and r["verdict"] == "PASS" for p in past if p["stage"] == "IS"
                   for r in p["results"]):
            raise SystemExit(f"{name} has no recorded in-sample PASS; out-of-sample stays closed")
        stage, results = "OOS", [decide_oos(evaluate(m, name, OOS))]
    else:
        stage, results = "IS", decide_is([evaluate(m, n, IS) for n in RULES])
    with open(ledger, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(dict(stamp, stage=stage, results=results)) + "\n")
    for r in results:
        print(json.dumps(r, indent=1))


if __name__ == "__main__":
    main(sys.argv[1:])
