"""Dynamic option contract and expiry discovery.

Nothing here hard-codes an expiry date, a strike or a trading symbol. Expiries
come from `GET /v2/option/contract` and are filtered against the current IST
date, so the system keeps working across weekly rollovers, expiry-day changes
and exchange holiday shifts without a code edit.
"""

import math
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Iterable, Sequence

from app.broker.upstox import BrokerDataError, UpstoxClient
from app.config.settings import Settings
from app.market_data.models import OptionType
from app.utils.logging import get_logger
from app.utils.time_utils import trading_date

LOGGER = get_logger("contracts")


@dataclass(frozen=True)
class Contract:
    """One tradeable option contract as reported by the broker."""

    instrument_key: str
    trading_symbol: str
    expiry: str
    strike: float
    option_type: OptionType
    lot_size: int
    tick_size: float
    weekly: bool
    underlying_key: str

    @property
    def expiry_date(self) -> date | None:
        return _parse_date(self.expiry)


def _parse_date(text: Any) -> date | None:
    if not isinstance(text, str) or not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    result = float(value)
    return None if result != result else result


def parse_contracts(rows: Iterable[dict[str, Any]]) -> list[Contract]:
    """Convert broker rows into `Contract` objects, dropping unusable ones."""
    result: list[Contract] = []
    for row in rows:
        option_type = str(row.get("instrument_type", "")).upper()
        if option_type not in ("CE", "PE"):
            continue
        strike = _number(row.get("strike_price"))
        key = row.get("instrument_key")
        expiry = _parse_date(row.get("expiry"))
        if strike is None or strike <= 0 or not isinstance(key, str) or not key or expiry is None:
            continue
        lot_size = _number(row.get("lot_size")) or _number(row.get("minimum_lot")) or 0.0
        result.append(Contract(
            instrument_key=key,
            trading_symbol=str(row.get("trading_symbol") or key),
            expiry=expiry.isoformat(),
            strike=strike,
            option_type=OptionType.CE if option_type == "CE" else OptionType.PE,
            lot_size=int(lot_size) if lot_size > 0 else 0,
            tick_size=_number(row.get("tick_size")) or 0.05,
            weekly=bool(row.get("weekly")),
            underlying_key=str(row.get("underlying_key") or ""),
        ))
    return result


def available_expiries(contracts: Sequence[Contract]) -> list[str]:
    """Distinct expiries, earliest first."""
    seen = {contract.expiry for contract in contracts}
    return sorted(seen)


def nearest_expiry(contracts: Sequence[Contract],
                   today: date | None = None,
                   min_days: int = 0) -> str | None:
    """The earliest expiry at least `min_days` calendar days away.

    With `min_days=0` expiry day itself is included: contracts still trade
    until the close. The runner passes MIN_DAYS_TO_EXPIRY (default 1), which
    deliberately moves to the next expiry on expiry day, because a long
    same-day option loses premium to time decay fastest of all and can lose
    even when the direction is right.
    """
    reference = today if today is not None else trading_date()
    earliest = reference + timedelta(days=max(min_days, 0))
    upcoming = sorted({contract.expiry for contract in contracts
                       if (_parse_date(contract.expiry) or reference) >= earliest})
    return upcoming[0] if upcoming else None


def atm_strike(spot: float, step: int) -> float:
    """Strike nearest to spot on the instrument's strike ladder.

    Exact midpoints round up. Python's built-in `round` uses banker's rounding,
    which would send 24925 to 24900 but 24975 to 25000 — the ATM would then
    depend on the parity of the strike index, which is both surprising and
    awkward to explain in an alert. Half-up is deterministic and predictable.
    """
    if step <= 0:
        raise ValueError("Strike step must be positive.")
    return float(math.floor(spot / step + 0.5) * step)


def strike_window(spot: float, step: int, each_side: int) -> list[float]:
    """ATM plus `each_side` strikes above and below, ascending."""
    centre = atm_strike(spot, step)
    return [centre + offset * step for offset in range(-each_side, each_side + 1)]


def infer_strike_step(contracts: Sequence[Contract], fallback: int) -> int:
    """Deduce the strike ladder spacing from the discovered contracts.

    Preferred over trusting configuration, because NSE has changed NIFTY strike
    spacing before and a stale STRIKE_STEP would silently misplace every ATM.
    """
    strikes = sorted({contract.strike for contract in contracts})
    if len(strikes) < 3:
        return fallback
    gaps: dict[int, int] = {}
    for index in range(1, len(strikes)):
        gap = int(round(strikes[index] - strikes[index - 1]))
        if gap > 0:
            gaps[gap] = gaps.get(gap, 0) + 1
    if not gaps:
        return fallback
    # The modal gap is the ladder; wider gaps are gaps in listed strikes.
    return max(gaps.items(), key=lambda item: (item[1], -item[0]))[0]


def infer_lot_size(contracts: Sequence[Contract], fallback: int) -> int:
    """Lot size reported by the broker, preferred over configuration."""
    sizes = [contract.lot_size for contract in contracts if contract.lot_size > 0]
    if not sizes:
        return fallback
    return max(set(sizes), key=sizes.count)


class ContractRegistry:
    """Discovered contracts for one underlying, refreshed on demand."""

    def __init__(self, settings: Settings, client: UpstoxClient) -> None:
        self.settings = settings
        self.client = client
        self._contracts: list[Contract] = []
        self._all_expiries: list[str] = []
        self._expiry: str | None = None
        self._strike_step: int = settings.instruments.strike_step
        self._lot_size: int = settings.risk.lot_size

    @property
    def contracts(self) -> tuple[Contract, ...]:
        return tuple(self._contracts)

    @property
    def expiry(self) -> str | None:
        return self._expiry

    @property
    def all_expiries(self) -> tuple[str, ...]:
        """Every unexpired-or-current expiry the broker listed at the last refresh."""
        return tuple(self._all_expiries)

    @property
    def strike_step(self) -> int:
        return self._strike_step

    @property
    def lot_size(self) -> int:
        return self._lot_size

    def refresh(self, today: date | None = None) -> str:
        """Discover contracts and settle on a target expiry. Returns the expiry."""
        underlying = self.settings.instruments.underlying_key
        rows = self.client.option_contracts(underlying)
        contracts = parse_contracts(rows)
        if not contracts:
            raise BrokerDataError(
                "No option contracts were returned for the configured underlying."
            )

        override = self.settings.instruments.expiry_override.strip()
        if override:
            expiries = available_expiries(contracts)
            if override not in expiries:
                raise BrokerDataError(
                    "OPTION_EXPIRY_OVERRIDE does not match any listed expiry. "
                    "Clear it to use the nearest valid expiry."
                )
            if date.fromisoformat(override) < (today or trading_date()):
                raise BrokerDataError("Configured expiry has already expired")
            expiry = override
            LOGGER.warning("Using configured expiry override instead of the nearest expiry")
        else:
            min_days = self.settings.instruments.min_days_to_expiry
            expiry = nearest_expiry(contracts, today, min_days)
            if expiry is None and min_days > 0:
                expiry = nearest_expiry(contracts, today)
                if expiry is not None:
                    LOGGER.warning("No expiry at least %d day(s) away; using %s",
                                   min_days, expiry)
            elif expiry is not None and expiry != nearest_expiry(contracts, today):
                LOGGER.info("Skipping the expiry under %d day(s) away; using %s",
                            min_days, expiry)
            if expiry is None:
                raise BrokerDataError("No unexpired option contracts are available.")

        self._all_expiries = available_expiries(contracts)
        self._contracts = [item for item in contracts if item.expiry == expiry]
        self._expiry = expiry
        self._strike_step = infer_strike_step(self._contracts,
                                              self.settings.instruments.strike_step)
        self._lot_size = infer_lot_size(self._contracts, self.settings.risk.lot_size)
        LOGGER.info("Discovered %d contracts for expiry %s (step %d, lot %d)",
                    len(self._contracts), expiry, self._strike_step, self._lot_size)
        return expiry

    def find(self, strike: float, option_type: OptionType) -> Contract | None:
        for contract in self._contracts:
            if contract.option_type is option_type and abs(contract.strike - strike) < 1e-6:
                return contract
        return None

    def keys_for_window(self, spot: float) -> list[str]:
        """Instrument keys for the monitored strike window, both sides."""
        window = strike_window(spot, self._strike_step,
                               self.settings.instruments.atm_strikes_each_side)
        keys: list[str] = []
        for strike in window:
            for option_type in (OptionType.CE, OptionType.PE):
                contract = self.find(strike, option_type)
                if contract is not None:
                    keys.append(contract.instrument_key)
        return keys
