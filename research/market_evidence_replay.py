"""Rebuild Market Evidence v1 records for a recorded session from its stored files.

    python -m research.market_evidence_replay 2026-11-05 [2026-11-04 ...]

Deterministic replay of the shadow layer (the engine itself is not re-run): every
cycle in signals.csv becomes one MarketEvidenceInput built only from what was stored
at or before that cycle (5m candles, the latest option-chain read, the snapshot's
VIX, the F3 futures tick file cut at the cycle time). Output goes to
<research>/market_evidence_replay/<day>/market_evidence.jsonl, never to the live
evidence file. Not stored, so MISSING in replay: the VIX percentile (vol level).
Replayed sessions are development data, not the forward evaluation sample.
"""

import csv
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.market_data.models import OptionChainSnapshot, OptionLeg, OptionMetrics, OptionStrike, OptionType  # noqa: E402
from app.market_evidence import config as evidence_config  # noqa: E402
from app.market_evidence.models import Bar, MarketEvidenceInput  # noqa: E402
from app.market_evidence.recorder import FILE_NAME, SessionState, TICK_ROOT, evaluate  # noqa: E402


def _f(value):
    try:
        return float(value) if value not in (None, "") else None
    except ValueError:
        return None


def _rows(path):
    if not path.exists():
        return []
    with open(path, encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def chains(folder):
    grouped = defaultdict(list)
    for row in _rows(folder / "option_chain.csv"):
        grouped[row["timestamp"]].append(row)
    out = []
    for stamp in sorted(grouped):
        rows = grouped[stamp]
        strikes = []
        for r in rows:
            legs = {}
            for kind, otype in (("ce", OptionType.CE), ("pe", OptionType.PE)):
                if not r.get(f"{kind}_instrument_key"):
                    legs[kind] = None
                    continue
                legs[kind] = OptionLeg(
                    instrument_key=r[f"{kind}_instrument_key"], option_type=otype,
                    last_price=_f(r.get(f"{kind}_ltp")), open_interest=_f(r.get(f"{kind}_oi")),
                    previous_open_interest=_f(r.get(f"{kind}_prev_oi")), volume=_f(r.get(f"{kind}_volume")),
                    bid_price=_f(r.get(f"{kind}_bid")), ask_price=_f(r.get(f"{kind}_ask")),
                    implied_volatility=_f(r.get(f"{kind}_iv")), delta=_f(r.get(f"{kind}_delta")),
                    gamma=_f(r.get(f"{kind}_gamma")), theta=_f(r.get(f"{kind}_theta")), vega=_f(r.get(f"{kind}_vega")))
            strikes.append(OptionStrike(strike=float(r["strike"]), expiry=r["expiry"], call=legs["ce"], put=legs["pe"]))
        out.append(OptionChainSnapshot(underlying_key="NSE_INDEX|Nifty 50", expiry=rows[0]["expiry"],
                                       fetched_at=datetime.fromisoformat(stamp), spot=_f(rows[0]["spot"]),
                                       strikes=tuple(strikes)))
    return out


def recorded_futures_key(day):
    files = sorted((TICK_ROOT / day).glob("NSE_FO_*.jsonl"), key=lambda p: p.stat().st_size, reverse=True)
    return files[0].stem.replace("NSE_FO_", "NSE_FO|") if files else None


def inputs(day, folder, stale_seconds=120):
    bars = []
    for r in _rows(folder / "candles_5m.csv"):
        if r.get("closed", "true").lower() == "true":
            bars.append(Bar(datetime.fromisoformat(r["timestamp"]), float(r["open"]), float(r["high"]),
                            float(r["low"]), float(r["close"])))
    bars.sort(key=lambda b: b.start)
    all_chains = chains(folder)
    snaps = {r["timestamp"]: r for r in _rows(folder / "market_snapshots.csv")}
    opened = {r["opened_at"]: r["position_id"] for r in _rows(folder / "paper_trades.csv") if r.get("opened_at")}
    key = recorded_futures_key(day)
    for s in _rows(folder / "signals.csv"):
        stamp = datetime.fromisoformat(s["timestamp"])
        start = datetime.fromisoformat(s["candle_start"])
        if stamp.date().isoformat() != day:
            continue
        chain = None
        for c in all_chains:
            if c.fetched_at <= stamp:
                chain = c
        snap = snaps.get(s["timestamp"], {})
        call_iv = put_iv = None
        if chain is not None and chain.strikes and _f(s.get("spot")):
            atm = min(chain.strikes, key=lambda row: abs(row.strike - float(s["spot"])))
            call_iv = atm.call.implied_volatility if atm.call else None
            put_iv = atm.put.implied_volatility if atm.put else None
        metrics = OptionMetrics(atm_iv=_f(snap.get("atm_iv")), atm_call_iv=call_iv, atm_put_iv=put_iv,
                                max_call_oi_strike=_f(snap.get("max_call_oi_strike")),
                                max_put_oi_strike=_f(snap.get("max_put_oi_strike")))
        decision = s.get("final_decision", "")
        yield MarketEvidenceInput(
            session_date=day, cycle_timestamp=stamp, candle_start=start, spot=_f(s.get("spot")),
            bars=tuple(b for b in bars if b.start <= start)[-400:], chain=chain, chain_stale_seconds=stale_seconds,
            option_metrics=metrics, vix=_f(snap.get("vix")), vix_percentile=None, vix_history_days=0,
            futures_key=key, existing_candidate=s.get("candidate") or "NO_TRADE",
            existing_score_bull=_f(s.get("bullish_score")), existing_score_bear=_f(s.get("bearish_score")),
            existing_decision=decision,
            existing_entry_taken=decision in ("BUY_CALL_ALERT", "BUY_PUT_ALERT"),
            paper_trade_id=opened.get(s["timestamp"]), engine_version="replay")


def replay(day, data_root, out_root, cfg=None, tick_root=TICK_ROOT):
    cfg = cfg or evidence_config.EvidenceThresholds()
    out_folder = Path(out_root) / day
    path = out_folder / FILE_NAME
    if path.exists():
        path.unlink()                         # replay output is derived and fully rebuilt
    state = SessionState(day, out_folder, out_root, cfg, Path(data_root) / "research", tick_root)
    records = []
    import json
    out_folder.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        for inp in inputs(day, Path(data_root) / day):
            stamp = inp.cycle_timestamp.isoformat()
            if stamp in state.recorded or (state.last_cycle and inp.cycle_timestamp <= state.last_cycle):
                continue
            record = evaluate(inp, state, cfg, tick_root)
            state.recorded.add(stamp)
            state.last_cycle = inp.cycle_timestamp
            handle.write(json.dumps(record, separators=(",", ":"), default=str) + "\n")
            records.append(record)
    return records, path


def main(argv):
    from app.config.settings import PROJECT_ROOT
    data_root = PROJECT_ROOT / "data"
    out_root = data_root / "research" / "market_evidence_replay"
    for day in argv:
        records, path = replay(day, data_root, out_root)
        counts = defaultdict(int)
        for r in records:
            counts[r["shadow_recommendation"]] += 1
        print(f"Market evidence replay {day}: {len(records)} cycles -> {path} {dict(counts)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
