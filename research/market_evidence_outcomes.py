"""Post-session forward outcomes for Market Evidence v1 records, plus the daily report.

    python -m research.market_evidence_outcomes --day 2026-11-06 [--root <data root>]

Runs after the session (watcher post-session job). Reads the day's evidence file and
the stored 5m spot candles, the order-flow bar CSV (futures) and paper_trades.csv,
and writes <root>/<day>/market_evidence_outcomes.jsonl: a SEPARATE file keyed by
cycle_timestamp. The live evidence file is never modified, and nothing computed
during the session can see these labels (no look-ahead by construction).

Labels per record. Reference = the spot recorded at the decision (cycle_timestamp);
outcome bars are those starting at/after the decision (10 s settle grace), so a
delayed cycle never gets credit for movement it had already seen:
  spot_return_{5,15,30,60}m      close of the bar ending h minutes after the first outcome
                                 bar's start, minus the reference, points
  futures_return_{5,15,30,60}m   same from the futures order-flow bars
  up/down excursions and, for a CALL/PUT candidate, MFE/MAE in its direction, {15,30,60}m
A horizon that runs past the last real bar (15:10 bar from 2026-08-03; 15:25 before)
is MISSING, never truncated. Paper trades are joined by paper_trade_id: net/gross P&L,
charges, R = net / initial risk (entry - stop premium) x quantity, spot excursions.
"""

import argparse
import csv
import json
import os
import statistics
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

HORIZONS = (5, 15, 30, 60)
EXCURSIONS = (15, 30, 60)
EVIDENCE = "market_evidence.jsonl"
OUTCOMES = "market_evidence_outcomes.jsonl"
# Median all-in ATM option hurdle in index points (2026-10-17 study), used only as a
# labelled cost PROXY for candidates that were not traded.
HURDLE = {15: 4.1, 30: 5.3, 60: 7.7}
# Cycles run a few seconds after the bar closes (scheduler settle delay); a bar that
# started at most this long before the decision still counts as "after" it.
SETTLE_GRACE = timedelta(seconds=10)


def _rows(path):
    if not Path(path).exists():
        return []
    with open(path, encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def _f(value):
    try:
        return float(value) if value not in (None, "") else None
    except ValueError:
        return None


def last_real_bar(day):
    return "15:10" if day >= "2026-08-03" else "15:25"


def spot_bars(folder, day):
    out = {}
    for r in _rows(Path(folder) / "candles_5m.csv"):
        if r["timestamp"][:10] == day and r.get("closed", "true").lower() == "true" \
                and r["timestamp"][11:16] <= last_real_bar(day):
            out[r["timestamp"][11:16]] = (float(r["high"]), float(r["low"]), float(r["close"]))
    return out


def futures_bars(research_root, day):
    return {r["time"]: _f(r.get("close")) for r in _rows(Path(research_root) / "orderflow" / f"{day}.csv")}


def required_clocks(evidence, day):
    """Every 5m bar from the first recorded cycle's bar to the last horizon bar that
    lies inside the real session: all must exist before outcomes are published."""
    anchors = [first_bar_after(r) for r in evidence if r.get("candle_start") and r.get("cycle_timestamp")]
    if not anchors:
        return []
    clock = min(start for start, _ in anchors)
    end = max(base for _, base in anchors) + timedelta(minutes=max(HORIZONS) - 5)
    limit = last_real_bar(day)
    out = []
    while clock <= end and clock.strftime("%H:%M") <= limit:
        out.append(clock.strftime("%H:%M"))
        clock += timedelta(minutes=5)
    return out


def _clock(start, minutes):
    return (start + timedelta(minutes=minutes)).strftime("%H:%M")


def first_bar_after(record):
    """Start of the first 5m bar that begins at/after the decision (minus SETTLE_GRACE).
    A normal cycle (a few seconds after the close) gets the next bar; a delayed one
    skips the bar it had already partly seen, so no label uses pre-decision prices."""
    start = datetime.fromisoformat(record["candle_start"])
    cycle = datetime.fromisoformat(record["cycle_timestamp"])
    base = start + timedelta(minutes=5)
    while base < cycle - SETTLE_GRACE:
        base += timedelta(minutes=5)
    return start, base


def label(record, spot, fut, trades):
    start, base = first_bar_after(record)
    key = start.strftime("%H:%M")
    out = {"cycle_timestamp": record["cycle_timestamp"], "candle_start": record["candle_start"],
           "first_outcome_bar": base.strftime("%H:%M")}
    # Reference = price the decision actually saw: the recorded spot (decision time);
    # the completed bar's close only when no spot was recorded.
    spot_ref = record.get("spot") if isinstance(record.get("spot"), (int, float)) else None
    ref_close = spot_ref if spot_ref is not None else (spot[key][2] if key in spot else None)
    fref = record.get("futures") if isinstance(record.get("futures"), (int, float)) else fut.get(key)
    for h in HORIZONS:
        end_clock = _clock(base, h - 5)
        if end_clock > last_real_bar(start.date().isoformat()):
            # Beyond the last real session bar: MISSING for spot AND futures alike.
            out[f"spot_return_{h}m"] = out[f"futures_return_{h}m"] = None
            continue
        later = spot.get(end_clock)
        out[f"spot_return_{h}m"] = (later[2] - ref_close) if ref_close is not None and later else None
        flater = fut.get(end_clock)
        out[f"futures_return_{h}m"] = (flater - fref) if fref is not None and flater is not None else None
    candidate = record.get("existing_signal")
    sign = 1 if candidate == "CALL_CANDIDATE" else -1 if candidate == "PUT_CANDIDATE" else 0
    # Excursions use only bars that START at/after the decision (no settle grace): a
    # bar's high/low may come from any moment inside it. The window still ends at the
    # same h-minute mark, so it is one bar shorter for a cycle a few seconds late.
    cycle = datetime.fromisoformat(record["cycle_timestamp"])
    exc_base = base if base >= cycle else base + timedelta(minutes=5)
    out["first_excursion_bar"] = exc_base.strftime("%H:%M")
    for h in EXCURSIONS:
        last = base + timedelta(minutes=h - 5)
        window = []
        clock = exc_base
        while clock <= last:
            window.append(spot.get(clock.strftime("%H:%M")))
            clock += timedelta(minutes=5)
        if ref_close is None or not window or any(w is None for w in window):
            out[f"up_{h}m"] = out[f"down_{h}m"] = out[f"MFE_{h}m"] = out[f"MAE_{h}m"] = None
            continue
        up = max(w[0] for w in window) - ref_close
        down = ref_close - min(w[1] for w in window)
        out[f"up_{h}m"], out[f"down_{h}m"] = up, down
        out[f"MFE_{h}m"] = (up if sign > 0 else down) if sign else None
        out[f"MAE_{h}m"] = (down if sign > 0 else up) if sign else None
    for h in (15, 30, 60):
        move = out[f"spot_return_{h}m"]
        out[f"directional_{h}m"] = move * sign if sign and move is not None else None
        out[f"net_proxy_{h}m"] = (move * sign - HURDLE[h]) if sign and move is not None else None
    # A trade is attached only to its ENTRY cycle: HOLD/EXIT cycles also carry the id,
    # and counting them would repeat one trade with evidence seen after entry.
    trade = trades.get(record.get("paper_trade_id") or "") if record.get("existing_entry_taken") else None
    if trade:
        net, charges = _f(trade.get("total_pnl")), _f(trade.get("charges"))
        entry, stop, qty = _f(trade.get("entry_premium")), _f(trade.get("stop_premium")), _f(trade.get("quantity"))
        risk = (entry - stop) * qty if None not in (entry, stop, qty) and entry > stop else None
        out["trade"] = {"net_pnl": net, "costs": charges,
                        "gross_pnl": (net + charges) if None not in (net, charges) else None,
                        "trade_R": (net / risk) if net is not None and risk else None,
                        "max_favourable_spot": _f(trade.get("highest_spot")),
                        "max_adverse_spot": _f(trade.get("lowest_spot")),
                        "exit_reason": trade.get("exit_reason"), "status": trade.get("status")}
    return out


def records(path):
    out = []
    if not Path(path).exists():
        return out
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
    return out


def run(day, root, research_root, source_root=None):
    """Evidence and outcomes live in <root>/<day>; candles and trades in <source_root>/<day>
    (the same folder in production; the live data folder for a replayed sample)."""
    folder = Path(root) / day
    source = Path(source_root or root) / day
    evidence = records(folder / EVIDENCE)
    target = folder / OUTCOMES
    if not evidence:
        return None, "no evidence records"
    if target.exists():
        return records(target), "already labelled (write-once)"
    spot = spot_bars(source, day)
    fut = futures_bars(research_root, day)
    trades = {r["position_id"]: r for r in _rows(source / "paper_trades.csv") if r.get("position_id")}
    # Outcomes are write-once, so a missing or unfinished input DEFERS publication
    # (the job reports it and can be re-run) instead of freezing absent labels.
    missing_inputs = []
    needed = required_clocks(evidence, day)
    if not spot:
        missing_inputs.append("5m candles")
    elif any(clock not in spot for clock in needed):
        gaps = [clock for clock in needed if clock not in spot]
        missing_inputs.append(f"5m candles incomplete ({len(gaps)} bars, first {gaps[0]})")
    if any(r.get("futures") is not None for r in evidence):
        if not fut:
            missing_inputs.append("order-flow bars (orderflow_bars job)")
        elif needed and max(fut) < needed[-1]:
            # A futures bar can be legitimately absent (feed gap), but a file that
            # stops early means the job ran on a partial day.
            missing_inputs.append(f"order-flow bars end at {max(fut)} (need {needed[-1]})")
    for r in evidence:
        if r.get("existing_entry_taken") and r.get("paper_trade_id"):
            trade = trades.get(r["paper_trade_id"])
            if trade is None or (trade.get("status") or "").upper() != "CLOSED":
                missing_inputs.append(f"closed paper trade {r['paper_trade_id']}")
    if missing_inputs:
        return None, "DEFERRED: missing " + ", ".join(sorted(set(missing_inputs)))
    labelled = [label(r, spot, fut, trades) for r in evidence]
    tmp = target.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as handle:
        for item in labelled:
            handle.write(json.dumps(item, separators=(",", ":")) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    replace_with_retry(tmp, target)
    return labelled, "labelled"


def replace_with_retry(tmp, target, sleep=time.sleep):
    """Windows can refuse a replace while OneDrive/antivirus holds the file (2026-10-12
    incidents): same bounded retry as app.utils.durable_artifacts. If every attempt
    fails the temporary file stays for the next run and the error propagates."""
    from app.utils.durable_artifacts import _REPLACE_RETRY_SECONDS
    for delay in _REPLACE_RETRY_SECONDS:
        try:
            os.replace(tmp, target)
            return
        except PermissionError:
            sleep(delay)
    os.replace(tmp, target)


def _mean(values):
    values = [v for v in values if v is not None]
    return (statistics.fmean(values), len(values)) if values else (None, 0)


def daily_report(day, evidence, outcomes):
    by_stamp = {o["cycle_timestamp"]: o for o in outcomes or []}
    usable = [r for r in evidence if not r.get("data_quality", {}).get("closing_session_bar")]
    candidates = [r for r in usable if r.get("existing_signal") in ("CALL_CANDIDATE", "PUT_CANDIDATE")]
    groups = {g: [r for r in candidates if r.get("relation_to_existing") == g]
              for g in ("SUPPORTS", "CONFLICTS", "NEUTRAL", "INSUFFICIENT_DATA")}
    entries = [r for r in usable if r.get("existing_entry_taken")]
    lines = [f"Market Evidence v1 {day} (SHADOW; report only, no edge is claimed from one session)",
             f"cycles observed: {len(evidence)} (closing-auction bars excluded below: {len(evidence) - len(usable)})",
             f"current candidates: {len(candidates)}",
             *(f"  {g.lower().replace('_', ' ')}: {len(v)}" for g, v in groups.items()),
             f"paper entries: {len(entries)}; supported {sum(r.get('relation_to_existing') == 'SUPPORTS' for r in entries)}, "
             f"conflicted {sum(r.get('relation_to_existing') == 'CONFLICTS' for r in entries)}"]
    for g in ("SUPPORTS", "CONFLICTS"):
        mean, n = _mean([by_stamp.get(r["cycle_timestamp"], {}).get("net_proxy_30m") for r in groups[g]])
        tr, tn = _mean([(by_stamp.get(r["cycle_timestamp"], {}).get("trade") or {}).get("trade_R") for r in groups[g]])
        lines.append(f"forward ({g.lower()}): 30m directional points after the {HURDLE[30]}-pt cost proxy "
                     f"{'n/a' if mean is None else f'{mean:+.1f}'} (n={n}); paper trade mean R "
                     f"{'n/a' if tr is None else f'{tr:+.2f}'} (n={tn})")
    quality = [r.get("data_quality_score") for r in usable if r.get("data_quality_score") is not None]
    if quality:
        lines.append(f"data quality: median {statistics.median(quality):.2f}; order flow "
                     f"{sum(r.get('order_flow_data_quality') == 'AVAILABLE' for r in usable)}/{len(usable)} cycles AVAILABLE")
    lines.append("Market evidence: " + (f"{len(candidates)} candidates, {len(groups['SUPPORTS'])} supported, "
                                        f"{len(groups['CONFLICTS'])} conflicted; no conclusion before the registered sample size"))
    return lines


def main(argv=None):
    from app.config.settings import PROJECT_ROOT, load_settings
    parser = argparse.ArgumentParser()
    parser.add_argument("--day", required=True)
    parser.add_argument("--root", default=None, help="data root (default: DATA_DIR)")
    parser.add_argument("--source", default=None, help="root holding candles/trades (default: --root)")
    args = parser.parse_args(argv)
    root = Path(args.root) if args.root else load_settings().storage.data_path()
    research_root = PROJECT_ROOT / "data" / "research"           # where orderflow_bars writes
    outcomes, state = run(args.day, root, research_root, args.source)
    evidence = records(root / args.day / EVIDENCE)
    if outcomes is None:
        print(f"Market evidence: {args.day} {state}")
        return 2 if state.startswith("DEFERRED") else 0
    lines = daily_report(args.day, evidence, outcomes)
    (root / args.day / "market_evidence_report.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
