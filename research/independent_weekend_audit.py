"""Independent specification-only VX1/ER1 reproduction, frozen before target review.

No imports from the implementations under audit. Reads only exposed IS inputs;
writes audit evidence locally. No broker, orders, candidate registration or promotion.
"""
import csv
import hashlib
import json
import math
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "data/research/independent_weekend_audit"
HISTORY = Path("C:/NiftyData/history")
END = "2026-01-31"


def load(name):
    days = defaultdict(list)
    hashes = {}
    for p in sorted((HISTORY / "index").glob(f"{name}_5m_*.csv")):
        if p.stem[-7:] > END[:7]:
            continue
        raw = p.read_bytes()
        hashes[str(p)] = hashlib.sha256(raw).hexdigest()
        for r in csv.DictReader(raw.decode("utf-8-sig").splitlines()):
            ts = r["timestamp"]
            if "2022-01-03" <= ts[:10] <= END and "09:15" <= ts[11:16] <= "15:25":
                days[ts[:10]].append((ts, *(float(r[k]) for k in ("open", "high", "low", "close"))))
    for bars in days.values():
        bars.sort()
    return days, hashes


def vx_rows(nifty, vix):
    eligible = sorted(d for d, b in nifty.items() if len(b) >= 70)
    result, rejected = [], defaultdict(int)
    for day in eligible[1:]:  # build_days has no prior session for its first date
        if not any(d < day for d in vix):
            continue
        bars = nifty[day]
        v = {b[0]: b[4] for b in vix.get(day, [])}
        by_time = {b[0]: b for b in bars}
        for i, b in enumerate(bars):
            ts, _, _, _, close = b
            if not "10:15" <= ts[11:16] <= "14:05":
                continue
            if i < 12 or i + 12 >= len(bars) or ts not in v or v[ts] <= 0:
                rejected["missing_context"] += 1
                continue
            t = datetime.fromisoformat(ts)
            target = (t + timedelta(minutes=60)).isoformat()
            if target not in by_time:
                rejected["missing_endpoint"] += 1
                continue
            if any((t + timedelta(minutes=5 * j)).isoformat() not in by_time for j in range(-12, 13)):
                rejected["missing_path"] += 1
                continue
            rv = math.sqrt(sum(math.log(bars[j][4] / bars[j-1][4]) ** 2 for j in range(i-11, i+1)) / 12)
            iv = v[ts] / 100 / math.sqrt(252 * 75)
            future = by_time[target][4]
            result.append({"timestamp": ts, "x": rv / iv,
                           "y": abs(math.log(future / close)) / (iv * math.sqrt(12)),
                           "move": abs(future-close), "target_start": target})
    return result, dict(rejected)


def efficiency(bars, opened, direction):
    end = datetime.fromisoformat(opened) - timedelta(minutes=5)
    closed = [b for b in bars if datetime.fromisoformat(b[0]) <= end]
    if len(closed) < 3 or closed[0][0][11:16] != "09:15":
        return None
    prices = [closed[0][1]] + [b[4] for b in closed]
    path = sum(abs(b-a) for a, b in zip(prices, prices[1:]))
    return direction * (prices[-1]-prices[0]) / path if path else 0.0


def run():
    OUT.mkdir(parents=True, exist_ok=True)
    nifty, hashes = load("NIFTY")
    vix, vh = load("VIX")
    hashes.update(vh)
    vx, skips = vx_rows(nifty, vix)
    x = np.array([r["x"] for r in vx])
    y = np.array([r["y"] for r in vx])
    cuts = np.quantile(x, [1/3, 2/3])
    bins = np.searchsorted(cuts, x, side="right")
    means = [float(y[bins == j].mean()) for j in range(3)]
    train = np.array([r["timestamp"][:10] < "2024-01-01" for r in vx])
    event = np.array([r["move"] >= 9 for r in vx], dtype=float)
    probs = [float(event[train & (bins == j)].mean()) for j in range(3)]
    base = float(event[train].mean())
    brier = float(np.mean((np.array(probs)[bins[~train]]-event[~train])**2))
    base_brier = float(np.mean((base-event[~train])**2))
    # Diagnostic train-only cuts, explicitly not another strategy or acceptance test.
    train_cuts = np.quantile(x[train], [1/3, 2/3])
    train_bins = np.searchsorted(train_cuts, x, side="right")
    train_probs = [float(event[train & (train_bins == j)].mean()) for j in range(3)]
    train_brier = float(np.mean((np.array(train_probs)[train_bins[~train]]-event[~train])**2))
    bp = HISTORY / "backtests/baseline_20261013.csv"
    raw = bp.read_bytes()
    hashes[str(bp)] = hashlib.sha256(raw).hexdigest()
    er, excluded = [], 0
    for r in csv.DictReader(raw.decode("utf-8-sig").splitlines()):
        if not "2024-10-01" <= r["day"] <= END:
            continue
        opened = f'{r["day"]}T{r["opened"]}:00+05:30'
        s = efficiency(nifty[r["day"]], opened, 1 if r["direction"] == "CALL" else -1)
        if s is None:
            excluded += 1
            continue
        er.append({"day": r["day"], "opened": r["opened"], "s": s, "net": float(r["net"]), "kept": s >= .4})
    kept = [r for r in er if r["kept"]]
    dropped = [r for r in er if not r["kept"]]
    weekly = defaultdict(lambda: [0., 0., 0., 0.])
    for r in er:
        k = datetime.fromisoformat(r["day"]).isocalendar()[:2]
        w = weekly[k]
        w[0] += r["net"] if r["kept"] else 0
        w[1] += r["net"]
        w[2] += 1
        w[3] += int(r["kept"])
    a = np.array(list(weekly.values()))
    rng = np.random.default_rng(20261017)
    ix = rng.integers(0, len(a), (10000, len(a)))
    totals = a[ix].sum(axis=1)
    # Same-opportunity portfolio effect: a dropped trade is a zero, not removed.
    paired_delta = (totals[:, 0]-totals[:, 1]) / totals[:, 2]
    summary = {"scope": "EXPOSED_IS_ONLY; no promotion", "blind_source_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
               "source_hashes": hashes,
               "vx1": {"n": len(vx), "sessions": len({r["timestamp"][:10] for r in vx}),
                       "cuts": cuts.tolist(), "means": means, "D": means[2]-means[0], "skips": skips,
                       "probabilities": probs, "brier": brier, "base_brier": base_brier,
                       "skill": 1-brier/base_brier, "train_only_cuts": train_cuts.tolist(), "train_only_brier": train_brier},
               "er1": {"n": len(er), "excluded": excluded, "kept": len(kept),
                       "kept_mean": sum(r["net"] for r in kept)/len(kept),
                       "dropped_mean": sum(r["net"] for r in dropped)/len(dropped),
                       "base_total": sum(r["net"] for r in er), "gated_total": sum(r["net"] for r in kept),
                       "paired_delta_per_opportunity": float(np.mean([r["net"] * (-1 if not r["kept"] else 0) for r in er])),
                       "paired_weekly_97_5_ci": np.quantile(paired_delta, [.0125, .9875]).tolist()}}
    for name, records in (("blind_vx1", vx), ("blind_er1", er)):
        with (OUT / f"{name}.csv").open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, records[0].keys())
            writer.writeheader()
            writer.writerows(records)
    (OUT / "blind_reproduction.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps({k: v for k, v in summary.items() if k != "source_hashes"}, indent=2))


if __name__ == "__main__":
    run()
