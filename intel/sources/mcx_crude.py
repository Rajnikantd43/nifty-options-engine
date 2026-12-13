"""MCX crude oil futures quotes with dynamic, explicit contract selection.

Front-month policy (deterministic, documented in docs/INTEL.md):
  From the stored MCX instrument master, take rows with segment MCX_FO,
  instrument_type FUT and underlying_symbol exactly "CRUDEOIL" (the 100-barrel
  contract; CRUDEOILM mini is excluded). Choose the earliest expiry that is MORE
  than `roll_hours_before_expiry` (default 72) hours after now. Ties are an error.

Every quote record carries the contract identity (instrument key, trading
symbol, expiry, lot size). When the selected contract changes, a `rollover`
record is written. Prices of different contracts are never joined into one
series and no move is ever computed across a rollover. Brent/WTI are never used
as a substitute: if the MCX quote is unavailable, the record says so.
"""

from datetime import datetime, timedelta

from app.utils.time_utils import IST
from intel.sources.common import epoch_ms, optional_number, quote_row
from intel.store import make_record

NAME = "mcx_crude"
UNDERLYING = "CRUDEOIL"
DEFAULT_ROLL_HOURS = 72


class ContractSelectionError(RuntimeError):
    pass


def select_front_month(rows, now: datetime, roll_hours: float = DEFAULT_ROLL_HOURS) -> dict:
    cutoff = now + timedelta(hours=roll_hours)
    candidates = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        if (row.get("segment") != "MCX_FO" or row.get("instrument_type") != "FUT"
                or row.get("underlying_symbol") != UNDERLYING):
            continue
        expiry_ms = row.get("expiry")
        if isinstance(expiry_ms, bool) or not isinstance(expiry_ms, (int, float)):
            continue
        expiry = datetime.fromtimestamp(expiry_ms / 1000, IST)
        if expiry > cutoff:
            candidates.append((expiry, row))
    if not candidates:
        raise ContractSelectionError("NO_ELIGIBLE_CONTRACT")
    candidates.sort(key=lambda item: item[0])
    if len(candidates) > 1 and candidates[0][0] == candidates[1][0]:
        raise ContractSelectionError("AMBIGUOUS_FRONT_MONTH")
    expiry, row = candidates[0]
    return {"instrument_key": row["instrument_key"], "trading_symbol": row.get("trading_symbol"),
            "underlying_symbol": UNDERLYING, "underlying_key": row.get("underlying_key"),
            "expiry": expiry.isoformat(), "lot_size": row.get("lot_size"),
            "price_quote_unit": row.get("price_quote_unit"),
            "policy": f"earliest CRUDEOIL FUT expiring more than {roll_hours:g}h after observation"}


class McxCrudeSource:
    name = NAME
    network = True

    def __init__(self, client, master_loader, store=None, options: dict | None = None):
        """master_loader(now) -> (rows, info); store is used read-only for the last selection."""
        options = options or {}
        self.client = client
        self.gate = client.gate
        self.master_loader = master_loader
        self.store = store
        self.roll_hours = float(options.get("roll_hours_before_expiry", DEFAULT_ROLL_HOURS))
        self.stale_after = int(options.get("quote_stale_after_seconds", 900))
        self._last = None

    def poll(self, now: datetime) -> list[dict]:
        rows, info = self.master_loader(now)
        contract = select_front_month(rows, now, self.roll_hours)
        records = []
        master_flags = ["MASTER_STALE"] if info.get("stale") else []
        if self._last is None and self.store is not None:
            stored = self.store.latest(NAME, "selection")       # read once, at first poll
            self._last = stored["payload"] if stored else None
        previous = self._last
        prior = previous["instrument_key"] if previous else None
        selection = dict(contract, master_sha256=info.get("sha256"), master_fetched_at=info.get("fetched_at"))
        records.append(make_record(NAME, "selection", selection, observed_at=now, collected_at=now,
                                   available_at=now, collection_mode="LIVE", quality_flags=master_flags,
                                   provenance={"method": "master_selection", "provider": "upstox"}))
        if prior is not None and prior != contract["instrument_key"]:
            records.append(make_record(
                NAME, f"rollover|{prior}|{contract['instrument_key']}",
                {"from": previous, "to": contract, "rule": contract["policy"],
                 "note": "series are separate; no price is carried across this rollover"},
                observed_at=now, collected_at=now, available_at=now, collection_mode="LIVE",
                provenance={"method": "rollover", "provider": "upstox"}))
        records.append(self._quote(contract, now, master_flags))
        self._last = selection          # only once the whole poll succeeded
        return records

    def _quote(self, contract, now, flags):
        key = contract["instrument_key"]
        row = quote_row(self.client.quote(key), key)
        traded = epoch_ms(row.get("last_trade_time"), now)
        price = optional_number(row.get("last_price"))
        flags = list(flags)
        status = "OK"
        if traded is None:
            status = "INVALID"
            flags.append("LAST_TRADE_TIME_IMPLAUSIBLE")
        elif (now - traded).total_seconds() > self.stale_after:
            status = "STALE"
            flags.append("LAST_SESSION_PRICE_NOT_LIVE")
        if price is None or price <= 0:
            status = "INVALID"
            flags.append("PRICE_MISSING")
        ohlc = row.get("ohlc") if isinstance(row.get("ohlc"), dict) else {}
        body = {
            "contract": contract,
            "last_price": price if price and price > 0 else None,
            "currency": "INR", "unit": contract.get("price_quote_unit"),
            "last_trade_time": traded.isoformat() if traded else None,
            "net_change": optional_number(row.get("net_change")),
            "ohlc": {k: optional_number(ohlc.get(k)) for k in ("open", "high", "low", "close")},
            "volume": optional_number(row.get("volume")), "oi": optional_number(row.get("oi")),
        }
        stamp = traded.isoformat() if traded else f"observed:{now.isoformat()}"
        return make_record(NAME, f"{key}|Q|{stamp}", body, observed_at=now, collected_at=now,
                           source_time=traded, available_at=now, status=status,
                           collection_mode="LIVE", stale_after_seconds=self.stale_after,
                           quality_flags=flags,
                           provenance={"method": "rest_quote", "provider": "upstox",
                                       "endpoint": "v2/market-quote/quotes"})
