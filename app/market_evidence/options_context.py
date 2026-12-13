"""Option-chain context for ATM and nearby strikes. Never a direction vote.

Call or put volume is NOT read as bullish or bearish. Volume is recorded per side,
and an abnormal-volume ratio compares this cycle's traded volume with the same
clock bucket in prior sessions' evidence records (never today's).

Traded volume per cycle = sum over the near-ATM strikes present in BOTH this chain
and the previous one of (cumulative volume now - before), scaled to 5 minutes by the
time between the two chain reads. A negative difference (provider reset) is
rejected, not clipped. The first cycle after a start has no previous chain: MISSING.

spread_pct = (ask - bid) / mid with mid = (ask + bid) / 2; INVALID when a side is
missing, non-positive, or the quote is crossed.
"""

import json
import statistics
from datetime import datetime, time as dtime
from pathlib import Path

from app.market_evidence.models import finite, invalid, missing, ok
from app.utils.time_utils import IST

LEG_FIELDS = ("volume", "open_interest", "implied_volatility", "bid_price", "ask_price",
              "delta", "theta", "vega")


def chain_usable(inp):
    chain = inp.chain
    if chain is None:
        return False, "no option chain"
    age = (inp.cycle_timestamp - chain.fetched_at).total_seconds()
    if not 0 <= age <= inp.chain_stale_seconds:
        return False, f"chain {age:.0f}s old"
    if not chain.strikes:
        return False, "chain has no strikes"
    return True, ""


def atm_strike(chain, spot):
    if chain is None or not finite(spot) or not chain.strikes:
        return None
    return min(chain.strikes, key=lambda row: abs(row.strike - spot)).strike


def spread_pct(bid, ask):
    if not (finite(bid) and finite(ask)) or bid <= 0 or ask <= 0 or ask < bid:
        return invalid("bid/ask missing, non-positive or crossed")
    mid = (ask + bid) / 2.0
    return ok((ask - bid) / mid) if mid > 0 else invalid("non-positive mid")


def _near(chain, atm, n):
    strikes = sorted({row.strike for row in chain.strikes})
    if atm not in strikes:
        return []
    i = strikes.index(atm)
    wanted = set(strikes[max(0, i - n):i + n + 1])
    return [row for row in chain.strikes if row.strike in wanted]


def _leg(row, kind):
    leg = row.call if kind == "CE" else row.put
    if leg is None:
        return None
    out = {name: getattr(leg, name, None) for name in LEG_FIELDS}
    out["spread_pct"] = spread_pct(out["bid_price"], out["ask_price"]).value
    return out


def traded_volume(chain, previous, atm, n):
    """{CE: volume, PE: volume} per 5 minutes over near-ATM strikes, or reasons."""
    if previous is None:
        return None, "no previous chain this session"
    minutes = (chain.fetched_at - previous.fetched_at).total_seconds() / 60.0
    if minutes <= 0:
        return None, "chain not refreshed since the last cycle"
    if minutes > 15:
        return None, "previous chain older than 15 minutes"
    if previous.expiry != chain.expiry:
        return None, "expiry changed between chain reads (different contracts)"
    # Keyed by instrument: the same strike in another expiry is a different contract.
    before = {getattr(leg, "instrument_key", None): getattr(leg, "volume", None)
              for row in previous.strikes for leg in (row.call, row.put) if leg is not None}
    totals = {"CE": 0.0, "PE": 0.0}
    pairs = {"CE": 0, "PE": 0}
    near = _near(chain, atm, n)
    for row in near:
        for kind in ("CE", "PE"):
            leg = row.call if kind == "CE" else row.put
            now = getattr(leg, "volume", None)
            then = before.get(getattr(leg, "instrument_key", None)) if leg is not None else None
            if not (finite(now) and finite(then)):
                continue
            if now < then:
                return None, "cumulative option volume decreased (provider reset)"
            totals[kind] += now - then
            pairs[kind] += 1
    scale = 5.0 / minutes
    # A side counts only when EVERY near-ATM strike had a usable pair: a partial sum
    # would understate volume, and no pairs at all must stay MISSING, never zero.
    return {k: (totals[k] * scale if near and pairs[k] == len(near) else None) for k in totals}, \
        "volume not reported for every near-ATM strike in both chain reads"


def volume_baseline(day_folders, clock, lookback):
    """{CE: [...], PE: [...]} traded volume at this clock from prior sessions' evidence files."""
    out = {"CE": [], "PE": []}
    for folder in day_folders[-lookback:]:
        path = Path(folder) / "market_evidence.jsonl"
        try:
            with open(path, encoding="utf-8") as handle:
                for line in handle:
                    try:
                        record = json.loads(line)
                    except ValueError:
                        continue
                    if record.get("candle_start", "")[11:16] != clock:
                        continue
                    for kind, key in (("CE", "ce_volume_5m"), ("PE", "pe_volume_5m")):
                        value = record.get(key)
                        if finite(value):
                            out[kind].append(value)
        except OSError:
            continue
    return out


def compute(inp, previous_chain, baseline, cfg) -> dict:
    usable, why = chain_usable(inp)
    out = {}
    names = ("atm_strike", "strikes", "ce_volume_5m", "pe_volume_5m", "option_volume_ratio_ce",
             "option_volume_ratio_pe", "option_volume_percentile_ce", "option_volume_percentile_pe",
             "atm_spread_pct", "total_near_ce_oi", "total_near_pe_oi")
    expiry = _expiry(inp)
    if not usable:
        out = {name: missing(why) for name in names + ("max_call_oi_strike", "max_put_oi_strike")}
        out.update(expiry)
        return out
    chain = inp.chain
    atm = atm_strike(chain, inp.spot)
    out["atm_strike"] = ok(atm)
    rows = _near(chain, atm, cfg.nearby_strikes)
    out["strikes"] = ok([{"strike": row.strike, "CE": _leg(row, "CE"), "PE": _leg(row, "PE")} for row in rows],
                        f"chain {chain.fetched_at:%H:%M:%S}")
    atm_row = next((row for row in rows if row.strike == atm), None)
    spreads = [spread_pct(getattr(leg, "bid_price", None), getattr(leg, "ask_price", None))
               for leg in ((atm_row.call, atm_row.put) if atm_row else ()) if leg is not None]
    good = [s.value for s in spreads if s.ok]
    out["atm_spread_pct"] = ok(sum(good) / len(good)) if good else invalid("no valid ATM quote")
    for kind in ("CE", "PE"):
        ois = [getattr(row.call if kind == "CE" else row.put, "open_interest", None) for row in rows]
        ois = [v for v in ois if finite(v)]
        out[f"total_near_{kind.lower()}_oi"] = ok(sum(ois)) if ois else missing("OI not reported")
    volumes, reason = traded_volume(chain, previous_chain, atm, cfg.nearby_strikes)
    for kind in ("CE", "PE"):
        k = kind.lower()
        if volumes is None:
            out[f"{k}_volume_5m"] = missing(reason)
            out[f"option_volume_ratio_{k}"] = out[f"option_volume_percentile_{k}"] = missing(reason)
            continue
        value = volumes[kind]
        if value is None:
            out[f"{k}_volume_5m"] = missing(reason)
            out[f"option_volume_ratio_{k}"] = out[f"option_volume_percentile_{k}"] = missing(reason)
            continue
        out[f"{k}_volume_5m"] = ok(value)
        sample = [v for v in baseline.get(kind, []) if v > 0]
        if len(sample) >= cfg.option_volume_min_sessions:
            median = statistics.median(sample)
            out[f"option_volume_ratio_{k}"] = ok(value / median, f"median of {len(sample)} prior sessions")
            out[f"option_volume_percentile_{k}"] = ok(100.0 * sum(v < value for v in sample) / len(sample))
        else:
            why = f"{len(sample)} prior sessions at this clock (< {cfg.option_volume_min_sessions})"
            out[f"option_volume_ratio_{k}"] = out[f"option_volume_percentile_{k}"] = missing(why)
    out.update(expiry)
    metrics = inp.option_metrics
    for name in ("max_call_oi_strike", "max_put_oi_strike"):
        value = getattr(metrics, name, None)
        out[name] = ok(value, "recorded for future pinning research only") if finite(value) else missing("not reported")
    return out


def _expiry(inp):
    expiry = getattr(inp.chain, "expiry", None) if inp.chain is not None else None
    try:
        day = datetime.strptime(expiry, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        reason = "no expiry in chain"
        return {"days_to_expiry": missing(reason), "minutes_to_expiry": missing(reason),
                "expiry_day": missing(reason)}
    now = inp.cycle_timestamp
    end = datetime.combine(day, dtime(15, 30), IST)
    return {"days_to_expiry": ok((day - now.date()).days), "expiry": ok(expiry),
            "minutes_to_expiry": ok(max(0.0, (end - now).total_seconds() / 60.0)),
            "expiry_day": ok(day == now.date())}
