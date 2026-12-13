"""Render a CLAUDE PAPER DESK chart: 5-minute candles with the paper entry, stop and target marked.

Source: the app's stored 5-minute candles (data/<day>/candles_5m.csv). This is NOT a
screenshot of the Upstox chart. Only closed real bars are drawn: bars stamped after
15:10 are excluded (synthetic after the cut-off), and a bar is drawn only once it has closed
by the --as-of time.

    .venv\\Scripts\\python.exe scripts\\claude_chart_snapshot.py 2026-10-13 --as-of 14:40 ^
        --direction LONG --entry 22590.2 --stop 22560 --target 22651 --entry-time 14:25
"""

import argparse
import csv
import sys
from datetime import datetime, timedelta
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.patches import Rectangle  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from claude_desk_score import LAST_REAL_STAMP  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
# 24 Oct: the live runtime folder (DATA_DIR) may be local, outside <project>/data.
from app.config.runtime_paths import data_root  # noqa: E402
DATA = data_root()
BAR = timedelta(minutes=5)
GREEN, RED, BLUE = "#1a7f37", "#c62828", "#1565c0"


def load_bars(day, as_of, data_dir=None):
    """Closed, real bars of one session up to as_of (HH:MM). Returns [(clock, o, h, l, c)]."""
    path = (data_dir or DATA) / day / "candles_5m.csv"
    as_of_dt = datetime.strptime(f"{day} {as_of}", "%Y-%m-%d %H:%M")
    bars = []
    with open(path, newline="", encoding="utf-8-sig") as fh:
        for row in csv.DictReader(fh):
            start = datetime.fromisoformat(row["timestamp"]).replace(tzinfo=None)
            if start.strftime("%Y-%m-%d") != day:
                continue
            clock = start.strftime("%H:%M")
            if clock < "09:15" or clock > LAST_REAL_STAMP or start + BAR > as_of_dt:
                continue
            bars.append((clock, float(row["open"]), float(row["high"]),
                         float(row["low"]), float(row["close"])))
    return bars


def draw_structure(ax, day, as_of, bars):
    """Open FVGs, supply/demand zones (last two sessions) and the latest Fibonacci leg, drawn behind candles."""
    import claude_structure as cs
    allb = [b for b in cs.load_5m(day) if b.start.strftime("%Y-%m-%d") < day or
            (b.start.strftime("%Y-%m-%d") == day and b.start.strftime("%H:%M") <= as_of)]
    today = [b for b in allb if b.start.strftime("%Y-%m-%d") == day]
    if not today:
        return
    dates = sorted({b.start.date() for b in allb})
    recent = dates[-2] if len(dates) >= 2 else dates[0]
    index = {b[0]: i for i, b in enumerate(bars)}
    n = len(bars)

    def x_of(t):
        return index.get(t.strftime("%H:%M"), 0) if t.strftime("%Y-%m-%d") == day else 0

    for f in cs.fvgs(allb, cs.MIN_GAP[5]):
        if f["time"].date() < recent or f["status"] != "open":
            continue
        x0 = x_of(f["time"])
        color = GREEN if f["kind"] == "bull" else RED
        lo, hi = f["zone"]
        ax.add_patch(Rectangle((x0 - 0.5, lo), n - x0 + 0.5, hi - lo, color=color, alpha=0.10, zorder=0))
    for z in cs.supply_demand(allb, cs.atr(allb)):
        if z["time"].date() < recent:
            continue
        x0 = x_of(z["time"])
        color = "#1565c0" if z["kind"] == "demand" else "#ef6c00"
        lo, hi = z["zone"]
        ax.add_patch(Rectangle((x0 - 0.5, lo), n - x0 + 0.5, hi - lo, color=color, alpha=0.12, zorder=0))
    sw = cs.swings(today, k=cs.K)
    fib = cs.fib_levels(today, sw)
    if fib:
        for r, price in fib["retracement"].items():
            ax.axhline(price, color="#6a1b9a", linestyle=":", linewidth=0.9, zorder=1)
            ax.text(n + 0.6, price, f"fib {r} {price:.2f}", color="#6a1b9a", fontsize=7, va="center")


def render(day, as_of, out, direction=None, entry=None, stop=None, target=None,
           entry_time=None, data_dir=None, structure=False):
    bars = load_bars(day, as_of, data_dir)
    if not bars:
        raise SystemExit(f"no closed real bars for {day} up to {as_of}")

    levels = [v for v in (entry, stop, target) if v is not None]
    lows = [b[3] for b in bars] + levels
    highs = [b[2] for b in bars] + levels
    span = max(highs) - min(lows)
    pad = max(span * 0.08, 5.0)

    fig, ax = plt.subplots(figsize=(11, 6.2), dpi=110)
    n = len(bars)
    if structure:
        draw_structure(ax, day, as_of, bars)
    for i, (_, o, h, l, c) in enumerate(bars):
        color = GREEN if c >= o else RED
        ax.plot([i, i], [l, h], color=color, linewidth=1)
        body_low, body_high = min(o, c), max(o, c)
        ax.add_patch(Rectangle((i - 0.35, body_low), 0.7, max(body_high - body_low, 0.25),
                               color=color))

    if entry is not None and stop is not None and target is not None:
        ax.axhspan(min(entry, stop), max(entry, stop), color=RED, alpha=0.08)
        ax.axhspan(min(entry, target), max(entry, target), color=GREEN, alpha=0.08)
        ax.axhline(entry, color=BLUE, linewidth=1.4)
        ax.axhline(stop, color=RED, linestyle="--", linewidth=1.2)
        ax.axhline(target, color=GREEN, linestyle="--", linewidth=1.2)
        x_label = n + 0.6
        ax.text(x_label, entry, f"ENTRY {entry:.2f}", color=BLUE, va="center", fontsize=9,
                fontweight="bold")
        ax.text(x_label, stop, f"SL {stop:.2f}", color=RED, va="center", fontsize=9,
                fontweight="bold")
        ax.text(x_label, target, f"TGT {target:.2f}", color=GREEN, va="center", fontsize=9,
                fontweight="bold")
        if entry_time:
            idx = next((i for i, b in enumerate(bars) if b[0] == entry_time), None)
            if idx is not None:
                marker = "^" if direction == "LONG" else "v"
                ax.scatter([idx], [entry], marker=marker, s=120, color=BLUE, zorder=5)

    ax.set_xlim(-1, n + 12)
    ax.set_ylim(min(lows) - pad, max(highs) + pad)
    step = max(1, n // 12)
    ax.set_xticks(range(0, n, step))
    ax.set_xticklabels([bars[i][0] for i in range(0, n, step)], fontsize=8)
    ax.set_ylabel("index points")
    ax.grid(alpha=0.2)

    title = f"NIFTY 50 5m | CLAUDE PAPER DESK | {day} as of {as_of}"
    if direction and entry is not None:
        title += f"\n{direction} paper plan: entry {entry:.2f}  stop {stop:.2f}  target {target:.2f}"
    ax.set_title(title, fontsize=11, loc="left")
    fig.text(0.01, 0.01, "Paper test by Claude - not investment advice. Source: app candle store "
             "(not a screenshot of the Upstox chart). Bars after 15:10 are excluded.",
             fontsize=7, color="#555555")
    fig.tight_layout(rect=(0, 0.03, 1, 1))
    fig.savefig(out, dpi=110)
    plt.close(fig)
    return Path(out)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("day")
    parser.add_argument("--as-of", required=True, help="HH:MM; bars must have closed by this time")
    parser.add_argument("--direction", choices=("LONG", "SHORT"))
    parser.add_argument("--entry", type=float)
    parser.add_argument("--stop", type=float)
    parser.add_argument("--target", type=float)
    parser.add_argument("--entry-time", help="HH:MM of the entry bar, marked with an arrow")
    parser.add_argument("--out", help="output PNG path (default data/<day>/chart_<as-of>.png)")
    parser.add_argument("--structure", action="store_true",
                        help="overlay open FVGs, supply/demand zones and the latest fib leg")
    args = parser.parse_args(argv)
    if args.entry is not None and (args.stop is None or args.target is None):
        parser.error("--entry needs --stop and --target")
    out = args.out or DATA / args.day / f"chart_{args.as_of.replace(':', '')}.png"
    path = render(args.day, args.as_of, out, args.direction, args.entry, args.stop,
                  args.target, args.entry_time, structure=args.structure)
    print(f"wrote {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
