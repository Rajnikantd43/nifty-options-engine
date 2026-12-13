"""Research-only chart-signal study: Phase 2 events vs baselines on real option prints.

Reuses analyze_chart/adapt_phase2_result (events are availability-stamped, so one
pass per day is equivalent to a bar-by-bar replay; tests prove prefix invariance)
and research.option_sim pricing (traded 5m closes + modelled half-spread + charges).
In-sample window only; no OOS/holdout data are read. Exploratory, not a strategy.

    python -m research.chart_signal_study [--max-days N]
"""

from __future__ import annotations

import argparse
import csv
import json
import random
import statistics
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Callable, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.market_data.models import Candle  # noqa: E402
from app.utils.time_utils import parse_iso  # noqa: E402
from research.chart_phase2 import analyze_chart  # noqa: E402
from research.chart_research_adapter import ResearchChartEvent, adapt_phase2_result  # noqa: E402
from research.download_history import HISTORY_DIR  # noqa: E402
from research.evaluate import bootstrap  # noqa: E402

IS_START, IS_END = "2024-10-01", "2026-01-31"  # development window only
INSTRUMENT = "NSE_INDEX|Nifty 50"
HORIZON_MINUTES = 30
FIRST_ENTRY, LAST_ENTRY = "09:45", "14:30"
BARS_PER_DAY = 75
SIGNAL_TYPES = ("BOS", "CHOCH", "RANGE_BREAKOUT_UP", "RANGE_BREAKOUT_DOWN",
                "RETEST_ACCEPTED", "FAILED_BREAKOUT", "liquidity_sweep")
REPORT_DIR = Path(__file__).resolve().parent / "reports" / "chart_signal_study"


@dataclass(frozen=True)
class Signal:
    day: str
    kind: str
    direction: int
    available_at: datetime
    event_id: str
    reference_price: float


def _direction(event: ResearchChartEvent) -> int | None:
    """Trade direction implied by an event; failed breakouts and sweeps are fades."""
    if event.event_type == "liquidity_sweep":
        text = " ".join([a.role for a in event.anchors] +
                        [str(v) for pair in event.evidence_provenance for v in pair]).upper()
        if "HIGH_REJECTION" in text:
            return -1
        if "LOW_REJECTION" in text:
            return 1
        return None
    if event.direction not in (-1, 1):
        return None
    return -event.direction if event.event_type == "FAILED_BREAKOUT" else event.direction


def day_signals(day: str, candles: Sequence[Candle], *, as_of: datetime | None = None) -> list[Signal]:
    """First eligible signal per type, using only events available at `as_of`."""
    as_of = as_of or candles[-1].start + timedelta(minutes=candles[-1].interval_minutes)
    result = analyze_chart(candles, source_data_id=f"signal-study-{day}", as_of=as_of)
    snapshot = adapt_phase2_result(result, source_data_id=f"signal-study-{day}", as_of=as_of,
                                   instrument=INSTRUMENT, timeframe="5m")
    closes = {c.start + timedelta(minutes=c.interval_minutes): c.close for c in candles}
    seen, out = set(), []
    for event in sorted(snapshot.events, key=lambda e: (e.availability_timestamp, e.event_id)):
        if event.event_type not in SIGNAL_TYPES or event.event_type in seen:
            continue
        clock = event.availability_timestamp.strftime("%H:%M")
        direction = _direction(event)
        reference = closes.get(event.availability_timestamp)
        if direction is None or reference is None or not FIRST_ENTRY <= clock <= LAST_ENTRY:
            continue
        seen.add(event.event_type)
        out.append(Signal(day, event.event_type, direction, event.availability_timestamp,
                          event.event_id, reference))
    return out


def load_index_days(start: str = IS_START, end: str = IS_END) -> dict[str, list[Candle]]:
    """Complete, strictly ordered 75-bar sessions only; anything else is skipped."""
    days: dict[str, list[Candle]] = defaultdict(list)
    for path in sorted((HISTORY_DIR / "index").glob("NIFTY_5m_*.csv")):
        with open(path, encoding="utf-8") as handle:
            for row in csv.DictReader(handle):
                if start <= row["timestamp"][:10] <= end:
                    days[row["timestamp"][:10]].append(Candle(
                        INSTRUMENT, parse_iso(row["timestamp"]), 5, float(row["open"]),
                        float(row["high"]), float(row["low"]), float(row["close"]),
                        volume=0, closed=True))
    return {d: c for d, c in days.items() if len(c) == BARS_PER_DAY
            and all(b.start - a.start == timedelta(minutes=5) for a, b in zip(c, c[1:]))}


def last_closed_clock(moment: datetime) -> str:
    """Option bars are start-stamped: the last bar closed at `moment` starts 5 min earlier."""
    return (moment - timedelta(minutes=5)).strftime("%H:%M")


def price_signal(signal: Signal, direction: int, settings, *, price=None, expiry_for=None,
                 lot_size=None, half=None, charges=None, held=HORIZON_MINUTES):
    """Net rupees per unit for an ATM buy (CE long / PE short); None if unpriced."""
    from research import option_sim
    price = price or option_sim.price_at
    expiry_for = expiry_for or option_sim.expiry_for
    lot_size = lot_size or option_sim.lot_size
    half = half or option_sim.half
    charges = charges or option_sim.charges
    expiry = expiry_for(signal.day)
    if expiry is None:
        return None
    lot = lot_size(expiry)
    exit_at = signal.available_at + timedelta(minutes=held)
    if lot is None or exit_at.strftime("%H:%M") > "15:25":
        return None
    kind = "CE" if direction > 0 else "PE"
    return _net(price, kind, expiry, signal, exit_at, lot, half, charges, settings)


def _net(price, kind, expiry, signal, exit_at, lot, half, charges, settings):
    strike = int(round(signal.reference_price / 50.0) * 50)
    p_in = price(expiry, kind, strike, signal.day, last_closed_clock(signal.available_at))
    p_out = price(expiry, kind, strike, signal.day, last_closed_clock(exit_at))
    if p_in is None or p_out is None:
        return None
    fill_in, fill_out = p_in + half(p_in), max(p_out - half(p_out), 0.05)
    cost = charges(fill_in, lot, "BUY", settings) + charges(fill_out, lot, "SELL", settings)
    return ((fill_out - fill_in) * lot - cost) / lot


def momentum_direction(candles: Sequence[Candle], available_at: datetime, bars: int = 3) -> int | None:
    """Sign of the net close change over the last `bars` closed bars at the signal time."""
    closed = [c for c in candles if c.start + timedelta(minutes=5) <= available_at]
    if len(closed) <= bars:
        return None
    move = closed[-1].close - closed[-1 - bars].close
    return (move > 0) - (move < 0) or None


@lru_cache(maxsize=64)
def _futures(contract_file: str) -> dict[str, tuple[float, float]]:
    with open(contract_file, encoding="utf-8") as handle:
        return {r["timestamp"]: (float(r["close"]), float(r["oi"]))
                for r in csv.DictReader(handle) if r.get("oi") not in (None, "")}


def futures_confirmation(day: str, available_at: datetime, direction: int,
                         bars: int = 3, root: Path | None = None) -> str:
    """CONFIRMED / UNCONFIRMED from closed futures bars only; else UNAVAILABLE (never 0)."""
    root = root or HISTORY_DIR / "futures"
    files = sorted(p for p in root.glob("NIFTY_FUT_*.csv") if p.stem[-10:] >= day)
    if not files:
        return "UNAVAILABLE"
    data = _futures(str(files[0]))
    last = available_at - timedelta(minutes=5)
    first = last - timedelta(minutes=5 * bars)
    now, then = data.get(last.isoformat()), data.get(first.isoformat())
    if now is None or then is None:
        return "UNAVAILABLE"
    price_move, oi_move = now[0] - then[0], now[1] - then[1]
    agree = price_move * direction > 0 and oi_move > 0  # price with direction, OI building
    return "CONFIRMED" if agree else "UNCONFIRMED"


def summarize(values: Sequence[float]) -> dict:
    if not values:
        return {"n": 0}
    low, high = bootstrap(list(values))
    return {"n": len(values), "win_pct": round(100 * sum(v > 0 for v in values) / len(values), 1),
            "mean_net_per_unit": round(statistics.fmean(values), 3),
            "ci95": [round(low, 3), round(high, 3)] if low == low else None}


def run(max_days: int | None = None, settings=None) -> dict:
    from app.config.settings import load_settings
    settings = settings or load_settings()
    days = load_index_days()
    names = sorted(days)[:max_days] if max_days else sorted(days)
    rows, skipped = [], defaultdict(int)
    rng = random.Random(20261023)
    for day in names:
        candles = days[day]
        for sig in day_signals(day, candles):
            actual = price_signal(sig, sig.direction, settings)
            if actual is None:
                skipped["unpriced"] += 1
                continue
            fade = price_signal(sig, -sig.direction, settings)
            mom_dir = momentum_direction(candles, sig.available_at)
            momentum = price_signal(sig, mom_dir, settings) if mom_dir else None
            coin = price_signal(sig, rng.choice((-1, 1)), settings)
            rows.append({"day": day, "kind": sig.kind, "direction": sig.direction,
                         "time": sig.available_at.strftime("%H:%M"), "signal": actual,
                         "opposite": fade, "momentum": momentum, "coin_flip": coin,
                         "futures": futures_confirmation(day, sig.available_at, sig.direction)})
    report = {"window": [IS_START, IS_END], "days": len(names), "skipped": dict(skipped),
              "horizon_minutes": HORIZON_MINUTES, "by_kind": {}, "futures_filter": {}}
    for kind in SIGNAL_TYPES:
        sub = [r for r in rows if r["kind"] == kind]
        report["by_kind"][kind] = {
            name: summarize([r[name] for r in sub if r[name] is not None])
            for name in ("signal", "opposite", "momentum", "coin_flip")}
        paired = [r["signal"] - r["coin_flip"] for r in sub if r["coin_flip"] is not None]
        report["by_kind"][kind]["signal_minus_coin"] = summarize(paired)
        for tag in ("CONFIRMED", "UNCONFIRMED", "UNAVAILABLE"):
            report["futures_filter"].setdefault(kind, {})[tag] = summarize(
                [r["signal"] for r in sub if r["futures"] == tag])
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    (REPORT_DIR / "study.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


def render_examples(kinds: Sequence[str] = ("BOS", "CHOCH", "liquidity_sweep"),
                    output_dir: Path | None = None, settings=None) -> list[Path]:
    """Annotated charts for the first priced signal of each kind (hindsight view, exposed IS)."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from app.config.settings import load_settings
    settings = settings or load_settings()
    out_dir = output_dir or REPORT_DIR / "examples"
    out_dir.mkdir(parents=True, exist_ok=True)
    days, paths, todo = load_index_days(), [], list(kinds)
    for day in sorted(days):
        bars = days[day]
        for sig in day_signals(day, bars):
            net = price_signal(sig, sig.direction, settings) if sig.kind in todo else None
            if net is None:
                continue
            todo.remove(sig.kind)
            exit_at = sig.available_at + timedelta(minutes=HORIZON_MINUTES)
            exit_close = next(c.close for c in bars if c.start + timedelta(minutes=5) == exit_at)
            signal_bar = next(c for c in bars if c.start + timedelta(minutes=5) == sig.available_at)
            invalid = signal_bar.low if sig.direction > 0 else signal_bar.high
            move = (exit_close - sig.reference_price) * sig.direction
            fig, ax = plt.subplots(figsize=(11, 5.5))
            for c in bars:
                x, color = c.start, "#2e7d32" if c.close >= c.open else "#c62828"
                ax.plot([x, x], [c.low, c.high], color=color, lw=1)
                ax.plot([x, x], [c.open, c.close], color=color, lw=4)
            ax.axvline(sig.available_at, color="#1565c0", ls="--", lw=1)
            ax.axhline(sig.reference_price, color="#1565c0", lw=.8)
            ax.axhline(invalid, color="#ef6c00", ls=":", lw=1)
            ax.axvline(exit_at, color="#6a1b9a", ls="--", lw=1)
            ax.annotate(f"{sig.kind} {'LONG' if sig.direction > 0 else 'SHORT'}\nsignal+entry {sig.available_at:%H:%M}",
                        (sig.available_at, sig.reference_price), xytext=(8, 28),
                        textcoords="offset points", color="#1565c0", fontsize=8)
            ax.annotate(f"time exit {exit_at:%H:%M}", (exit_at, exit_close), xytext=(6, -24),
                        textcoords="offset points", color="#6a1b9a", fontsize=8)
            ax.text(bars[0].start, invalid, " reference invalidation (signal-bar extreme; NOT traded)",
                    color="#ef6c00", fontsize=7, va="bottom")
            ax.set_title(f"{day} {sig.kind} {sig.direction:+d} | index {move:+.1f} pts | ATM option net "
                         f"{net:+.2f}/unit after costs (close-print PROXY) | exposed in-sample", fontsize=9)
            path = out_dir / f"{day}_{sig.kind}_{sig.direction:+d}.png"
            fig.savefig(path, dpi=110, bbox_inches="tight")
            plt.close(fig)
            paths.append(path)
        if not todo:
            break
    return paths


def main(argv: list[str] | None = None) -> int:
    import logging
    logging.disable(logging.CRITICAL)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--max-days", type=int)
    parser.add_argument("--examples", action="store_true")
    args = parser.parse_args(argv)
    if args.examples:
        print(json.dumps([str(p) for p in render_examples()], indent=2))
        return 0
    print(json.dumps(run(args.max_days), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
