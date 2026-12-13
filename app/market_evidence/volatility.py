"""Volatility as STATE, never as a "predicted move > implied move" trade.

Earlier research: realised/implied median about 0.55 and big moves already priced
(M1), so nothing here votes for a direction.

Horizons (documented, fixed before evaluation):
  rv_short   stdev of the last 12 within-session 5m log returns, annualised, percent
  rv_medium  same over the last 75 returns (about one session)
  atm_iv     mean of the ATM call and put IV from the chain (percent, annualised)
  iv_rv_ratio = atm_iv / rv_medium ; rv_iv_ratio = rv_medium / atm_iv
  skew       IV(put at ATM - offset) - IV(call at ATM + offset), when both exist
Level comes from the engine's existing India VIX percentile (0-100 vs daily closes).
VIX / IV changes need this session's earlier cycles; after a restart they are
MISSING until enough cycles have been seen again.
"""

from datetime import timedelta

from app.market_evidence.models import finite, missing, ok, ratio


def _value_near(history, target, tolerance):
    best = None
    for moment, value in history:
        gap = abs((moment - target).total_seconds())
        if gap <= tolerance and (best is None or gap < best[0]):
            best = (gap, value)
    return None if best is None else best[1]


def _leg_iv(chain, strike, kind):
    if chain is None:
        return None
    for row in chain.strikes:
        if row.strike == strike:
            leg = row.call if kind == "CE" else row.put
            iv = getattr(leg, "implied_volatility", None) if leg is not None else None
            return iv if finite(iv) and iv > 0 else None
    return None


def compute(inp, struct, state, chain_ok, atm_strike, cfg) -> dict:
    out = {}
    now = inp.cycle_timestamp
    vix = inp.vix
    if finite(vix) and vix > 0:
        out["india_vix"] = ok(vix, "engine (fresh)")
        state.vix_history.append((now, vix))
        for minutes in (5, 15):
            then = _value_near(state.vix_history, now - timedelta(minutes=minutes), cfg.vix_change_tolerance_seconds)
            out[f"vix_change_{minutes}m"] = (ok(vix - then) if then is not None
                                             else missing("no VIX observation that long ago this session"))
    else:
        out["india_vix"] = missing("engine reported VIX stale or absent")
        out["vix_change_5m"] = out["vix_change_15m"] = missing("VIX unavailable")

    metrics = inp.option_metrics
    atm_iv = getattr(metrics, "atm_iv", None) if chain_ok else None
    call_iv = getattr(metrics, "atm_call_iv", None) if chain_ok else None
    put_iv = getattr(metrics, "atm_put_iv", None) if chain_ok else None
    why = "option chain stale or absent" if not chain_ok else "IV not reported"
    out["atm_iv"] = ok(atm_iv, "chain ATM") if finite(atm_iv) and atm_iv > 0 else missing(why)
    out["call_iv"] = ok(call_iv) if finite(call_iv) and call_iv > 0 else missing(why)
    out["put_iv"] = ok(put_iv) if finite(put_iv) and put_iv > 0 else missing(why)
    if out["atm_iv"].ok and state.last_iv is not None and \
            (now - state.last_iv[0]).total_seconds() <= cfg.iv_change_max_age_seconds:
        out["atm_iv_change"] = ok(atm_iv - state.last_iv[1])
    else:
        out["atm_iv_change"] = missing("no recent earlier ATM IV this session")
    if out["atm_iv"].ok:
        state.last_iv = (now, atm_iv)
    if chain_ok and atm_strike is not None:
        put_wing = _leg_iv(inp.chain, atm_strike - cfg.skew_offset_points, "PE")
        call_wing = _leg_iv(inp.chain, atm_strike + cfg.skew_offset_points, "CE")
        out["iv_skew"] = (ok(put_wing - call_wing, f"PE(ATM-{cfg.skew_offset_points}) - CE(ATM+{cfg.skew_offset_points})")
                          if put_wing is not None and call_wing is not None else missing("wing IV not reported"))
    else:
        out["iv_skew"] = missing(why)

    f = struct["features"]
    out["rv_short"], out["rv_medium"] = f["rv_short"], f["rv_medium"]
    if out["atm_iv"].ok and f["rv_medium"].ok:
        out["iv_rv_ratio"] = ok(ratio(atm_iv, f["rv_medium"].value)) if ratio(atm_iv, f["rv_medium"].value) else missing("zero RV")
        out["rv_iv_ratio"] = ok(ratio(f["rv_medium"].value, atm_iv))
    else:
        out["iv_rv_ratio"] = out["rv_iv_ratio"] = missing("ATM IV or medium RV unavailable")

    pct = inp.vix_percentile
    if finite(pct) and inp.vix_history_days > 0 and out["india_vix"].ok:
        level = ("VOL_LOW" if pct <= cfg.vol_low_percentile else
                 "VOL_HIGH" if pct >= cfg.vol_high_percentile else "VOL_NORMAL")
        out["vol_level"] = ok(level, f"VIX percentile {pct:.0f} of {inp.vix_history_days} daily closes")
    else:
        out["vol_level"] = missing("VIX percentile unavailable")
    trend = None
    if f["rv_short"].ok and f["rv_medium"].ok:
        r = ratio(f["rv_short"].value, f["rv_medium"].value)
        if r is not None:
            trend = ("VOL_EXPANDING" if r >= cfg.vol_expanding_ratio else
                     "VOL_COMPRESSING" if r <= cfg.vol_compressing_ratio else "VOL_STABLE")
            out["rv_short_medium_ratio"] = ok(r)
    out["vol_trend"] = ok(trend) if trend else missing("RV unavailable")
    if trend in ("VOL_EXPANDING", "VOL_COMPRESSING"):
        out["vol_regime"] = ok(trend)
    elif out["vol_level"].ok:
        out["vol_regime"] = ok(out["vol_level"].value)
    else:
        out["vol_regime"] = ok("UNKNOWN")
    return out
