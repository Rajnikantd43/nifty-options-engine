"""Forward test of DW1 (writer flow) and DW2 (flow + VIX), rules FROZEN 2026-10-12.

Same definitions as research/daywalk_study.py, applied to the live session's own
records, so the result is a genuine out-of-sample test that no one has seen.

    python -m research.forward_dw --predict          after ~09:46: log today's prediction (no outcome)
    python -m research.forward_dw --score            after 15:40: add today's outcome
    python -m research.forward_dw --score --day 2026-10-12   (source days are shown, never counted)
    python -m research.forward_dw --summary

Inputs (all written in real time by the trading session):
  data/<day>/decision_inputs.csv  full option chain (all strikes, OI) at the 09:20 and
                                  09:45 cycles = right after the 09:15 and 09:40 bars close
  data/<day>/candles_5m.csv       NIFTY 5m bars for entry (09:40 close), 60m (10:40 close)
                                  and EOD (15:05 close)
Live-vs-history differences (documented, fixed in advance): VIX change uses the 09:20 and
09:45 cycle readings (history: 09:15 bar open -> 09:40 bar close).

Ledgers (append-only): data/research/forward/dw_predictions.csv, dw_scores.csv.
Evaluation point: 30 counted sessions (from 2026-10-13). Pass = same rule as history:
mean EOD signed move > hurdle and weekly block-bootstrap CI low > hurdle.
"""

import argparse
import csv
import hashlib
import json
import statistics
import sys
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

FIRST_COUNTED_DAY = "2026-10-13"          # 8, 9, 12 Oct were the source days
STRIKE_BAND, MIN_STRIKES, THRESHOLD = 500, 10, 0.33
EVALUATE_AT = 30
UNDERLYING = "NSE_INDEX|Nifty 50"
OUT = ROOT / "data" / "research" / "forward"
RULE_SHA = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()[:16]


def _rows(path):
    if not Path(path).exists():
        return []
    csv.field_size_limit(10**9)
    with open(path, newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def _cycle(rows, start, end):
    for r in rows:
        clock = r["timestamp"][11:19]
        if start <= clock < end:
            data = json.loads(r["input_json"])
            return data.get("inputs", data)
    return None


def _bar(day_dir, day, clock):
    for r in _rows(day_dir / "candles_5m.csv"):
        if r.get("instrument_key") == UNDERLYING and r["timestamp"].startswith(f"{day}T{clock}"):
            return r
    return None


def _oi(inputs, center):
    calls = puts = 0.0
    nc = np_ = 0
    for s in (inputs.get("option_chain") or {}).get("strikes", []):
        if abs(float(s["strike"]) - center) > STRIKE_BAND:
            continue
        if (s.get("call") or {}).get("open_interest") is not None:
            calls += float(s["call"]["open_interest"]); nc += 1
        if (s.get("put") or {}).get("open_interest") is not None:
            puts += float(s["put"]["open_interest"]); np_ += 1
    return calls, puts, nc, np_


def predict(day):
    """The DW1/DW2 call for `day`, using only data available by 09:45."""
    day_dir = ROOT / "data" / day
    rows = _rows(day_dir / "decision_inputs.csv")
    base, now = _cycle(rows, "09:20:00", "09:25:00"), _cycle(rows, "09:45:00", "09:50:00")
    bar0915 = _bar(day_dir, day, "09:15")
    if base is None or now is None or bar0915 is None:
        return {"day": day, "status": "NO_DATA", "reason": "missing 09:20 / 09:45 cycle or 09:15 bar"}
    if base["option_chain"].get("expiry") != now["option_chain"].get("expiry"):
        return {"day": day, "status": "NO_DATA", "reason": "expiry changed between cycles"}
    center = float(bar0915["open"])
    c0, p0, nc0, np0 = _oi(base, center)
    c1, p1, nc1, np1 = _oi(now, center)
    if min(nc0, np0, nc1, np1) < MIN_STRIKES:
        return {"day": day, "status": "NO_DATA", "reason": "fewer than 10 strikes per side"}
    dc, dp = c1 - c0, p1 - p0
    ratio = (dp - dc) / (abs(dp) + abs(dc)) if (abs(dp) + abs(dc)) else 0.0
    direction = 1 if ratio >= THRESHOLD else -1 if ratio <= -THRESHOLD else 0
    vix0, vix1 = base.get("vix"), now.get("vix")
    vix_change = (vix1 - vix0) if isinstance(vix0, (int, float)) and isinstance(vix1, (int, float)) else None
    dw2 = bool(direction and vix_change is not None and vix_change * direction < 0)
    # DW1b/DW2b (addendum): OI at the 09:45 cycle minus each strike's previous-session OI.
    bc = bp = 0.0
    for s in now["option_chain"].get("strikes", []):
        if abs(float(s["strike"]) - center) > STRIKE_BAND:
            continue
        for leg, sign in (("call", "c"), ("put", "p")):
            x = s.get(leg) or {}
            if x.get("open_interest") is not None and x.get("previous_open_interest") is not None:
                change = float(x["open_interest"]) - float(x["previous_open_interest"])
                if sign == "c":
                    bc += change
                else:
                    bp += change
    ratio_b = (bp - bc) / (abs(bp) + abs(bc)) if (abs(bp) + abs(bc)) else 0.0
    direction_b = 1 if ratio_b >= THRESHOLD else -1 if ratio_b <= -THRESHOLD else 0
    vix_vs_prev = now.get("vix_change")
    dw2b = bool(direction_b and isinstance(vix_vs_prev, (int, float)) and vix_vs_prev * direction_b < 0)
    return {"day": day, "status": "OK", "expiry": now["option_chain"]["expiry"], "center": center,
            "strikes": min(nc0, np0, nc1, np1), "d_call_oi": round(dc), "d_put_oi": round(dp),
            "ratio": round(ratio, 4), "direction": direction, "vix_change": vix_change, "dw2": dw2,
            "b_d_call_oi": round(bc), "b_d_put_oi": round(bp), "ratio_b": round(ratio_b, 4),
            "direction_b": direction_b, "vix_change_vs_prev": vix_vs_prev, "dw2b": dw2b,
            "counted": day >= FIRST_COUNTED_DAY, "rule_sha": RULE_SHA}


def score(day):
    p = predict(day)
    if p["status"] != "OK":
        return p
    day_dir = ROOT / "data" / day
    entry, b60, eod = (_bar(day_dir, day, c) for c in ("09:40", "10:40", "15:05"))
    if entry is None:
        return dict(p, status="NO_DATA", reason="no 09:40 bar")
    e = float(entry["close"])
    move60 = float(b60["close"]) - e if b60 else None
    move_eod = float(eod["close"]) - e if eod else None
    signed = lambda move, d: round(d * move, 2) if move is not None and d else None
    p.update(entry=e, m60=signed(move60, p["direction"]), eod=signed(move_eod, p["direction"]),
             m60_b=signed(move60, p["direction_b"]), eod_b=signed(move_eod, p["direction_b"]),
             hurdle=round(4 + 5 * (15 * 60 + 10 - (9 * 60 + 45)) / 60, 1))
    return p


def _append(path, record):
    OUT.mkdir(parents=True, exist_ok=True)
    existing = {(r["day"]) for r in _rows(path)}
    if record["day"] in existing:
        return False                                  # append-only: never rewrite a day
    fields = list(record)
    new = not Path(path).exists()
    with open(path, "a", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        if new:
            writer.writeheader()
        writer.writerow(record)
    return True


def summary():
    from research.evaluate import block_bootstrap
    scored = [r for r in _rows(OUT / "dw_scores.csv") if r.get("counted") == "True"]
    print(f"Forward DW test since {FIRST_COUNTED_DAY}: {len(scored)} counted sessions scored "
          f"(evaluate each hypothesis at {EVALUATE_AT} signals).")
    has = lambda r, k: r.get(k) not in ("", None)
    variants = (("DW1 flow 09:15->09:40", "eod", [r for r in scored if has(r, "eod")]),
                ("DW2 DW1 + VIX", "eod", [r for r in scored if has(r, "eod") and r["dw2"] == "True"]),
                ("DW1b flow vs prev close", "eod_b", [r for r in scored if has(r, "eod_b")]),
                ("DW2b DW1b + VIX", "eod_b", [r for r in scored if has(r, "eod_b") and r["dw2b"] == "True"]))
    for name, key, subset in variants:
        if not subset:
            print(f"  {name}: no signals yet")
            continue
        values = [float(r[key]) for r in subset]
        hit = sum(v > 0 for v in values) / len(values) * 100
        line = f"  {name}: n={len(values)} hit {hit:.0f}% mean EOD {statistics.fmean(values):+.1f} pts (hurdle 31.1)"
        if len(values) >= EVALUATE_AT:
            mean, lo, hi, weeks, n, status = block_bootstrap([{"day": r["day"], "v": float(r[key])} for r in subset], value="v")
            verdict = "PASS" if status == "OK" and mean > 31.1 and lo > 31.1 else "FAIL"
            line += f" CI [{lo:+.1f}, {hi:+.1f}] -> {verdict}"
        print(line)


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--day", default=datetime.now().date().isoformat())
    parser.add_argument("--predict", action="store_true")
    parser.add_argument("--score", action="store_true")
    parser.add_argument("--summary", action="store_true")
    args = parser.parse_args(argv)
    if args.predict:
        p = dict(predict(args.day), logged_at=datetime.now().isoformat(timespec="seconds"))
        written = _append(OUT / "dw_predictions.csv", p) if p["status"] == "OK" and p["counted"] else False
        print(json.dumps(p, indent=1), "\nlogged" if written else "\n(not logged: source day, no data, or already logged)")
    if args.score:
        from app.config.settings import load_settings
        from app.reports.postmortem import NotFinal, ensure_final
        from app.utils.time_utils import now_ist
        try:
            ensure_final(load_settings().storage.data_path(), date.fromisoformat(args.day), now_ist())
        except NotFinal as error:
            print(f"Not scored: {error}", file=sys.stderr)
            return 3
        s = dict(score(args.day), scored_at=datetime.now().isoformat(timespec="seconds"))
        written = _append(OUT / "dw_scores.csv", s) if s["status"] == "OK" else False
        print(json.dumps(s, indent=1), "\nscored" if written else "\n(not written: no data or already scored)")
    if args.summary or not (args.predict or args.score):
        summary()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
