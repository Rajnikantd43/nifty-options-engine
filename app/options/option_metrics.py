"""Option-chain analytics: PCR, OI concentration, unwinding, IV and bias.

Two principles govern this module.

**PCR is not a direction.** A high put-call ratio is often read as bullish, but
it is equally consistent with heavy protective put buying in a falling market.
`pcr_oi` is computed and stored, and it contributes to `bias` only in
combination with where OI is being *added*, never on its own. Nothing in this
file returns a direction from PCR alone.

**Textbook OI rules are treated as evidence, not truth.** The four standard
price/OI combinations are implemented explicitly and named, because being able
to audit which rule fired matters more than the rule being right every time:

| Price | Open interest | Standard reading | Enum |
| --- | --- | --- | --- |
| up   | up   | new longs entering      | LONG_BUILDUP |
| down | up   | new shorts entering     | SHORT_BUILDUP |
| up   | down | shorts covering         | SHORT_COVERING |
| down | down | longs exiting           | LONG_UNWINDING |

For an *option* leg the reading inverts relative to the underlying, because
rising OI in calls with a falling call premium means call **writing**, which is
bearish for the underlying. `interpret_leg` reports the mechanical reading for
the contract; `directional_bias` combines both legs and is where the underlying
interpretation is formed. Whether these readings hold on any given day is an
empirical question this system records data to answer, not an assumption it
acts on blindly.
"""

from typing import Sequence

from app.config.settings import Settings
from app.market_data.models import (
    OIInterpretation, OptionChainSnapshot, OptionLeg, OptionMetrics, OptionStrike,
    OptionType,
)
from app.options.contracts import atm_strike

# An OI change smaller than this fraction of the leg's own OI is noise.
_OI_NOISE_FRACTION = 0.02
# A strike must hold at least this share of the window's OI to count as a wall.
_WALL_MIN_SHARE = 0.10
# Unwinding threshold: OI down by more than this share of its previous value.
_UNWIND_FRACTION = 0.10


def interpret_leg(leg: OptionLeg | None) -> OIInterpretation:
    """Mechanical price/OI reading for one option contract."""
    if leg is None:
        return OIInterpretation.INCONCLUSIVE
    price_change = leg.price_change
    oi_change = leg.oi_change
    if price_change is None or oi_change is None or leg.open_interest is None:
        return OIInterpretation.INCONCLUSIVE

    threshold = max(leg.open_interest * _OI_NOISE_FRACTION, 1.0)
    if abs(oi_change) < threshold or price_change == 0:
        return OIInterpretation.INCONCLUSIVE

    if price_change > 0 and oi_change > 0:
        return OIInterpretation.LONG_BUILDUP
    if price_change < 0 and oi_change > 0:
        return OIInterpretation.SHORT_BUILDUP
    if price_change > 0 and oi_change < 0:
        return OIInterpretation.SHORT_COVERING
    return OIInterpretation.LONG_UNWINDING


def _sum(values: Sequence[float | None]) -> float | None:
    present = [value for value in values if value is not None]
    return sum(present) if present else None


def _heaviest(strikes: Sequence[OptionStrike], option_type: OptionType,
              key: str) -> tuple[float | None, float | None]:
    """Strike with the largest value of `key`, and that value."""
    best_strike: float | None = None
    best_value: float | None = None
    for item in strikes:
        leg = item.leg(option_type)
        if leg is None:
            continue
        value = leg.open_interest if key == "oi" else leg.oi_change
        if value is None or value <= 0:
            continue
        if best_value is None or value > best_value:
            best_value, best_strike = value, item.strike
    return best_strike, best_value


def _unwinding(strikes: Sequence[OptionStrike],
               option_type: OptionType) -> tuple[float, ...]:
    """Strikes whose OI fell materially since the previous reading."""
    result: list[float] = []
    for item in strikes:
        leg = item.leg(option_type)
        if leg is None:
            continue
        change = leg.oi_change
        previous = leg.previous_open_interest
        if change is None or not previous:
            continue
        if change < 0 and abs(change) / previous >= _UNWIND_FRACTION:
            result.append(item.strike)
    return tuple(result)


def _wall(strikes: Sequence[OptionStrike], option_type: OptionType,
          spot: float, above: bool) -> float | None:
    """Heaviest OI strike on one side of spot, if it is a genuine concentration.

    A call "wall" is only meaningful above spot and a put "wall" below it; the
    share test stops a thinly populated window from nominating an arbitrary
    strike as resistance.
    """
    candidates = [item for item in strikes
                  if (item.strike > spot if above else item.strike < spot)]
    if not candidates:
        return None
    total = _sum([item.leg(option_type).open_interest if item.leg(option_type) else None
                  for item in strikes])
    if not total:
        return None
    strike, value = _heaviest(candidates, option_type, "oi")
    if strike is None or value is None:
        return None
    return strike if value / total >= _WALL_MIN_SHARE else None


def compute(chain: OptionChainSnapshot | None, spot: float | None,
            settings: Settings) -> OptionMetrics:
    """Derive every option-chain metric available from this snapshot."""
    if chain is None or not chain.strikes or spot is None:
        return OptionMetrics(bias_reasons=("option chain unavailable",))

    strikes = chain.strikes
    step = settings.instruments.strike_step
    atm = atm_strike(spot, step)
    atm_row = chain.strike_at(atm)
    if atm_row is None and strikes:
        # Fall back to the listed strike closest to spot.
        atm_row = min(strikes, key=lambda item: abs(item.strike - spot))
        atm = atm_row.strike

    call_oi = _sum([item.call.open_interest if item.call else None for item in strikes])
    put_oi = _sum([item.put.open_interest if item.put else None for item in strikes])
    call_oi_change = _sum([item.call.oi_change if item.call else None for item in strikes])
    put_oi_change = _sum([item.put.oi_change if item.put else None for item in strikes])

    pcr_oi = (put_oi / call_oi) if call_oi and put_oi is not None else None
    # A change-based PCR is only meaningful when calls actually added OI;
    # dividing by a negative or near-zero denominator produces a nonsense ratio.
    pcr_change = None
    if (call_oi_change is not None and put_oi_change is not None
            and call_oi_change > 0 and put_oi_change > 0):
        pcr_change = put_oi_change / call_oi_change

    max_call_oi, _ = _heaviest(strikes, OptionType.CE, "oi")
    max_put_oi, _ = _heaviest(strikes, OptionType.PE, "oi")
    max_call_add, call_add_value = _heaviest(strikes, OptionType.CE, "change")
    max_put_add, put_add_value = _heaviest(strikes, OptionType.PE, "change")

    call_iv = atm_row.call.implied_volatility if atm_row and atm_row.call else None
    put_iv = atm_row.put.implied_volatility if atm_row and atm_row.put else None
    atm_iv = None
    if call_iv is not None and put_iv is not None:
        atm_iv = (call_iv + put_iv) / 2.0
    elif call_iv is not None or put_iv is not None:
        atm_iv = call_iv if call_iv is not None else put_iv

    straddle = None
    if atm_row and atm_row.call and atm_row.put:
        call_price, put_price = atm_row.call.last_price, atm_row.put.last_price
        if call_price is not None and put_price is not None:
            straddle = call_price + put_price

    call_reading = interpret_leg(atm_row.call if atm_row else None)
    put_reading = interpret_leg(atm_row.put if atm_row else None)

    bias, reasons = directional_bias(
        call_reading=call_reading, put_reading=put_reading,
        pcr_oi=pcr_oi, pcr_change=pcr_change,
        max_call_add=max_call_add, max_put_add=max_put_add,
        call_add_value=call_add_value, put_add_value=put_add_value,
        spot=spot, directional_fixes=settings.strategy.directional_fixes,
    )

    with_greeks = sum(
        1 for item in strikes
        if (item.call and item.call.implied_volatility is not None)
        or (item.put and item.put.implied_volatility is not None)
    )

    return OptionMetrics(
        atm_strike=atm,
        total_call_oi=call_oi,
        total_put_oi=put_oi,
        pcr_oi=pcr_oi,
        total_call_oi_change=call_oi_change,
        total_put_oi_change=put_oi_change,
        pcr_oi_change=pcr_change,
        max_call_oi_strike=max_call_oi,
        max_put_oi_strike=max_put_oi,
        max_call_oi_addition_strike=max_call_add,
        max_put_oi_addition_strike=max_put_add,
        call_unwinding_strikes=_unwinding(strikes, OptionType.CE),
        put_unwinding_strikes=_unwinding(strikes, OptionType.PE),
        call_resistance=_wall(strikes, OptionType.CE, spot, above=True),
        put_support=_wall(strikes, OptionType.PE, spot, above=False),
        atm_straddle=straddle,
        atm_call_iv=call_iv,
        atm_put_iv=put_iv,
        atm_iv=atm_iv,
        call_oi_interpretation=call_reading,
        put_oi_interpretation=put_reading,
        bias=bias,
        bias_reasons=tuple(reasons),
        strikes_seen=len(strikes),
        strikes_with_greeks=with_greeks,
    )


def directional_bias(
    call_reading: OIInterpretation,
    put_reading: OIInterpretation,
    pcr_oi: float | None,
    pcr_change: float | None,
    max_call_add: float | None,
    max_put_add: float | None,
    call_add_value: float | None,
    put_add_value: float | None,
    spot: float,
    directional_fixes: bool = False,
) -> tuple[str, list[str]]:
    """Combine chain readings into BULLISH / BEARISH / NEUTRAL with reasons.

    PCR never votes alone. It is only allowed to reinforce a direction that OI
    *additions* already point to, because the same ratio is consistent with
    opposite market intentions.

    `directional_fixes`: writers covering remove the level they were defending, so call
    covering is bullish and put covering bearish (as the evidence layer's own unwinding rule
    says). The original rule scores both the other way round.
    """
    bullish = 0.0
    bearish = 0.0
    reasons: list[str] = []

    # Where fresh OI is being added is the primary read. Writers defend a level.
    if (max_put_add is not None and put_add_value
            and (call_add_value is None or put_add_value > call_add_value)):
        if max_put_add <= spot:
            bullish += 1.0
            reasons.append(f"heaviest OI addition is puts at {max_put_add:.0f}, below spot")
        else:
            reasons.append(f"heaviest put OI addition at {max_put_add:.0f} sits above spot")
    if (max_call_add is not None and call_add_value
            and (put_add_value is None or call_add_value > put_add_value)):
        if max_call_add >= spot:
            bearish += 1.0
            reasons.append(f"heaviest OI addition is calls at {max_call_add:.0f}, above spot")
        else:
            reasons.append(f"heaviest call OI addition at {max_call_add:.0f} sits below spot")

    # ATM leg readings. Call writing is bearish; put writing is bullish.
    if put_reading is OIInterpretation.SHORT_BUILDUP:
        bullish += 1.0
        reasons.append("ATM puts show writing (premium down, OI up)")
    elif put_reading is OIInterpretation.LONG_BUILDUP:
        bearish += 1.0
        reasons.append("ATM puts show buying (premium up, OI up)")
    elif put_reading is OIInterpretation.SHORT_COVERING:
        if directional_fixes:
            bearish += 0.5
        else:
            bullish += 0.5
        reasons.append("ATM put shorts are covering")

    if call_reading is OIInterpretation.SHORT_BUILDUP:
        bearish += 1.0
        reasons.append("ATM calls show writing (premium down, OI up)")
    elif call_reading is OIInterpretation.LONG_BUILDUP:
        bullish += 1.0
        reasons.append("ATM calls show buying (premium up, OI up)")
    elif call_reading is OIInterpretation.SHORT_COVERING:
        if directional_fixes:
            bullish += 0.5
        else:
            bearish += 0.5
        reasons.append("ATM call shorts are covering")

    # PCR only reinforces; it cannot create a direction.
    if pcr_oi is not None and (bullish or bearish):
        if pcr_oi > 1.2 and bullish > bearish:
            bullish += 0.5
            reasons.append(f"PCR {pcr_oi:.2f} supports the bullish read")
        elif pcr_oi < 0.8 and bearish > bullish:
            bearish += 0.5
            reasons.append(f"PCR {pcr_oi:.2f} supports the bearish read")
    if pcr_change is not None and (bullish or bearish):
        if pcr_change > 1.2 and bullish > bearish:
            bullish += 0.5
            reasons.append(f"change-in-OI PCR {pcr_change:.2f} supports the bullish read")
        elif pcr_change < 0.8 and bearish > bullish:
            bearish += 0.5
            reasons.append(f"change-in-OI PCR {pcr_change:.2f} supports the bearish read")

    if bullish > bearish and bullish >= 1.0:
        return "BULLISH", reasons
    if bearish > bullish and bearish >= 1.0:
        return "BEARISH", reasons
    if not reasons:
        reasons.append("option chain shows no decisive OI shift")
    return "NEUTRAL", reasons
