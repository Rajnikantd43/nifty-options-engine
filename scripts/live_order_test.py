"""Operator-controlled one-lot Upstox execution test (13 Nov 2026). Separate from the engine.

It never imports the engine, never reads or writes PAPER_MODE, and trades exactly ONE lot of an
instrument the operator names. Its orders are tagged `optest-...`, which the engine's order
reconciliation does not claim (engine tags: nifty-/stopN-/exitN-), and it refuses to send while the
engine could trade the same account unless LIVE_STOP is present and the engine holds nothing.

    python -m scripts.live_order_test plan     --instrument "NSE_FO|45401"
    python -m scripts.live_order_test simulate --instrument "NSE_FO|45401" --max-price 220 [--round-trip]
    python -m scripts.live_order_test execute  --instrument "NSE_FO|45401" --max-price 220 [--round-trip]

Preflight (always): the broker must show NO position and NO working order in the instrument, or
  nothing is sent.
Phase A (always): BUY LIMIT well BELOW the bid (should not fill) -> verified state -> MODIFY to
  another below-market price -> verified state -> CANCEL -> polled until terminal. Validates place /
  status / modify / cancel (the v3 modify endpoint had never been used live) with no intended fill.
  If it fills at all (even partly), the BUY is first closed for certain and every filled unit is
  sold back; the broker position is then verified flat.
Phase B (--round-trip only): BUY LIMIT at the fresh ask (never above --max-price) -> fill wait ->
  exchange SL SELL -> cancel SL -> SELL LIMIT under the bid -> broker position flat. Costs the
  spread plus about Rs 80 of charges for one lot.
`simulate` runs the same sequence against the existing DryRunOrders simulator with live (or
supplied) quotes; nothing is sent. `execute` additionally needs an interactive terminal and the
exact typed confirmation phrase. Every unknown outcome stops the sequence and names the order tag.
Balances and tokens are never printed.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, time as dtime
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

TICK = 0.05
TAG_PREFIX = "optest-"
ENGINE_TAG = re.compile(r"^(nifty|stop\d+|exit\d+)-")
MAX_PREMIUM_HARD = 400.0          # Rs per unit; a one-lot test never needs more
WINDOW = (dtime(9, 20), dtime(15, 0))
PASSIVE_DISCOUNT = 0.15           # phase A limit sits 15% under the bid
FILL_WAIT_SECONDS = 20
EXIT_BUFFER = 0.02
TEST_STOP_FRACTION = 0.10         # phase B protective stop 10% under the fill


def tick_up(price: float) -> float:
    return round(math.ceil(round(price / TICK, 6)) * TICK, 2)


def tick_down(price: float) -> float:
    return max(TICK, round(math.floor(round(price / TICK, 6)) * TICK, 2))


@dataclass
class Quote:
    bid: float | None
    ask: float | None
    ltp: float | None


@dataclass
class Report:
    mode: str
    instrument: str
    steps: list = field(default_factory=list)
    outcome: str = "NOT_RUN"

    def step(self, name: str, **fields) -> None:
        row = {"at": datetime.now().strftime("%H:%M:%S.%f")[:-3], "step": name, **fields}
        self.steps.append(row)
        print(json.dumps(row, default=str))


def confirmation_phrase(instrument: str, max_price: float, round_trip: bool) -> str:
    return f"{'ROUND TRIP' if round_trip else 'LIFECYCLE'} 1 LOT {instrument} MAX {max_price:.2f}"


def guard_errors(*, instrument: str, max_price: float, lot: int, quantity: int, now: datetime,
                 engine_running: bool, live_stop: bool, engine_open_trade: bool,
                 funds_ok: bool | None, ips_ok: bool | None) -> list[str]:
    """Every reason `execute` must refuse. Pure, so it is unit-tested directly."""
    errors = []
    if not instrument.startswith("NSE_FO|"):
        errors.append("instrument must be an NSE_FO option key")
    if quantity != lot:
        errors.append(f"quantity must be exactly one lot ({lot})")
    if not 0 < max_price <= MAX_PREMIUM_HARD:
        errors.append(f"--max-price must be within 0..{MAX_PREMIUM_HARD:.0f}")
    if now.weekday() >= 5 or not WINDOW[0] <= now.time() <= WINDOW[1]:
        errors.append("outside the 09:20-15:00 weekday test window")
    if engine_running and not live_stop:
        errors.append("the engine is running and LIVE_STOP is absent: it could trade the same account")
    if engine_open_trade:
        errors.append("the engine has an open or pending real trade today")
    if ips_ok is False:
        errors.append("no static IP registered with Upstox")
    if funds_ok is False:
        errors.append("available funds do not cover one lot at --max-price")
    return errors


CANCEL_CONFIRM_SECONDS = 10
READ_RETRIES = 3
TAG_LOOKUPS = 3
EXIT_RETRY_BUFFER = 0.05          # second exit attempt: 5% under the bid
WORKING = object()                # sentinel: an order exists but its final state is unknown


class Broker:
    """Every broker interaction of the test, each verified, never assumed (13 Nov 2026 brief).

    * place(): an unknown outcome is resolved by the order's tag in the order book; an order that
      cannot be found is reported, never re-sent.
    * read(): retried; persistent failure returns None and the caller treats the order as WORKING.
    * close(): a cancel is a request. The order is closed only when a status read shows it
      terminal; the terminal status carries the FILLED quantity, which the caller must account for.
    * held(): the broker's net position for the instrument (retried; None if unreadable).
    """

    def __init__(self, orders, report: Report, sleep, clock):
        from app.live.orders import OrderError, OrderUncertain
        self.orders, self.report, self.sleep, self.clock = orders, report, sleep, clock
        self.Error, self.Uncertain = OrderError, OrderUncertain

    def place(self, name, **order):
        start = self.clock()
        try:
            order_id = self.orders.place(**order)
        except self.Uncertain as error:
            self.report.step(name, ok=False, uncertain=True, error=str(error), tag=order["tag"])
            for _ in range(TAG_LOOKUPS):
                self.sleep(1.0)
                try:
                    found = [r for r in self.orders.order_book() if r.get("tag") == order["tag"]]
                except (self.Error, self.Uncertain):
                    continue
                if found:
                    self.report.step(name + "_FOUND_BY_TAG", order_id=found[0].get("order_id"))
                    return str(found[0].get("order_id")), None
                break                       # book read fine and the tag is absent
            return None, "UNKNOWN"
        except self.Error as error:
            self.report.step(name, ok=False, rejected=True, error=str(error), tag=order["tag"])
            return None, "REJECTED"
        self.report.step(name, ok=True, order_id=order_id, ms=round((self.clock() - start) * 1000),
                         price=order.get("price"), trigger=order.get("trigger_price"), qty=order.get("quantity"),
                         tag=order["tag"])
        return order_id, None

    def read(self, name, order_id):
        for attempt in range(READ_RETRIES):
            try:
                status = self.orders.status(order_id)
            except (self.Error, self.Uncertain) as error:
                self.report.step(name, ok=False, attempt=attempt + 1, error=str(error), order_id=order_id)
                self.sleep(1.0)
                continue
            self.report.step(name, ok=True, order_id=order_id, status=status.status,
                             filled=status.filled_quantity, pending=status.pending_quantity,
                             avg=status.average_price, message=status.message)
            return status
        return None

    def close(self, name, order_id):
        """Terminal status of the order after a verified close, or None (state unknown)."""
        status = self.read(name + "_STATE_BEFORE_CANCEL", order_id)
        if status is not None and status.terminal:
            return status
        try:
            self.orders.cancel(order_id)
            self.report.step(name + "_CANCEL_REQUESTED", order_id=order_id)
        except (self.Error, self.Uncertain) as error:     # it may have filled or ended meanwhile
            self.report.step(name + "_CANCEL_REQUESTED", ok=False, error=str(error), order_id=order_id)
        start = self.clock()
        while self.clock() - start < CANCEL_CONFIRM_SECONDS:
            status = self.read(name + "_STATE_AFTER_CANCEL", order_id)
            if status is not None and status.terminal:
                return status
            self.sleep(0.5)
        return None

    def held(self, instrument):
        for _ in range(READ_RETRIES):
            try:
                return int(self.orders.positions().get(instrument, 0))
            except (self.Error, self.Uncertain):
                self.sleep(1.0)
        return None

    def working_orders(self, instrument):
        try:
            return [r for r in self.orders.order_book()
                    if r.get("instrument_token") == instrument
                    and str(r.get("status") or "").lower() not in ("complete", "rejected", "cancelled")]
        except (self.Error, self.Uncertain):
            return None


def run_sequence(orders, quote: Callable[[], Quote], report: Report, *, instrument: str, lot: int,
                 max_price: float, round_trip: bool, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic) -> Report:
    """Phase A always, phase B on request. Works against UpstoxOrderClient or DryRunOrders.

    Invariant: no step returns while a test BUY could still fill unseen, and every unit any test
    BUY filled is either sold back (broker position verified flat) or named to the operator."""
    broker = Broker(orders, report, sleep, clock)
    stamp = datetime.now().strftime("%H%M%S")

    def stop(outcome: str, **fields) -> Report:
        report.outcome = outcome
        report.step("STOPPED", outcome=outcome, **fields)
        return report

    def done(outcome: str) -> Report:
        report.outcome = outcome
        report.step("DONE", outcome=outcome)
        return report

    def close_buy(name, order_id, tag):
        """Close a test BUY for certain, then flatten whatever it filled. Returns a Report when the
        test must end here (problem or flattened), or None when the BUY ended with nothing filled."""
        final = broker.close(name, order_id)
        if final is None:
            return stop(name + "_CLOSE_UNCONFIRMED", tag=tag, order_id=order_id,
                        action="cancel this order in the Upstox app, then check positions")
        if final.filled_quantity:
            report.step(name + "_FILLED", qty=final.filled_quantity, avg=final.average_price)
            return _flatten(broker, quote, report, instrument, final.filled_quantity, stamp, stop, done,
                            entry=final.average_price, ok_outcome="UNEXPECTED_FILL_SOLD_BACK_FLAT")
        return None

    # ---------------------------------------------------- conflict preflight (requirement 4)
    before = broker.held(instrument)
    working = broker.working_orders(instrument)
    report.step("PREFLIGHT_BROKER_STATE", held=before, working_orders=None if working is None else len(working))
    if before is None or working is None:
        return stop("PREFLIGHT_UNREADABLE", action="broker positions/order book unreadable; nothing was sent")
    if before != 0 or working:
        return stop("CONFLICT", held=before, working=len(working),
                    action="an existing position or working order in this instrument; nothing was sent")

    # ---------------------------------------------------------------- phase A
    q = quote()
    if not q.bid or q.bid <= 0:
        return stop("NO_QUOTE", detail="no live bid for the instrument")
    passive = tick_down(q.bid * (1 - PASSIVE_DISCOUNT))
    tag_a = f"{TAG_PREFIX}A{stamp}"
    order_a, problem = broker.place("A_PLACE_BUY_BELOW_MARKET", instrument_token=instrument, side="BUY",
                                    quantity=lot, order_type="LIMIT", price=passive, trigger_price=0.0, tag=tag_a)
    if problem == "REJECTED":
        return stop("A_PLACE_REJECTED", tag=tag_a, action="nothing was placed; read the broker message above")
    if problem == "UNKNOWN":
        return stop("ORDER_OUTCOME_UNKNOWN", tag=tag_a,
                    action="search the Upstox order book for this tag; cancel it if present")
    state = broker.read("A_STATE_BEFORE_MODIFY", order_a)
    if state is None or state.terminal or state.filled_quantity:
        # Unknown, rejected by the exchange, (partly) filled or ended: close for certain and account.
        ended = close_buy("A_CLOSE", order_a, tag_a)
        if ended is not None:
            return ended
        return stop("A_ENDED_BEFORE_MODIFY", status=None if state is None else state.status,
                    message=None if state is None else state.message)
    modified = tick_down(passive * 0.99)
    try:
        orders.modify(order_a, order_type="LIMIT", price=modified, trigger_price=0.0)
        report.step("A_MODIFY", ok=True, order_id=order_a, price=modified)
        modify_ok = True
    except (broker.Error, broker.Uncertain) as error:
        report.step("A_MODIFY", ok=False, order_id=order_a, price=modified, error=str(error),
                    uncertain=isinstance(error, broker.Uncertain))
        modify_ok = False
    broker.read("A_STATE_AFTER_MODIFY", order_a)
    ended = close_buy("A_CLOSE", order_a, tag_a)
    if ended is not None:
        return ended
    if not modify_ok:
        return stop("A_MODIFY_FAILED_ORDER_CLOSED", order_id=order_a,
                    action="modify did not succeed; the order is verified closed and nothing filled")
    if not round_trip:
        return _verify_flat(broker, report, instrument, stop, done, "LIFECYCLE_OK")

    # ---------------------------------------------------------------- phase B
    q = quote()
    if not q.ask or q.ask <= 0:
        return stop("NO_QUOTE", detail="no live ask for phase B")
    limit = tick_up(q.ask)
    if limit > max_price:
        return stop("ASK_ABOVE_MAX", ask=q.ask, max_price=max_price)
    tag_b = f"{TAG_PREFIX}B{stamp}"
    order_b, problem = broker.place("B_PLACE_BUY_AT_ASK", instrument_token=instrument, side="BUY",
                                    quantity=lot, order_type="LIMIT", price=limit, trigger_price=0.0, tag=tag_b)
    if problem == "REJECTED":
        return stop("B_PLACE_REJECTED", tag=tag_b, action="nothing was placed")
    if problem == "UNKNOWN":
        return stop("ORDER_OUTCOME_UNKNOWN", tag=tag_b,
                    action="search the Upstox order book for this tag; cancel it and close any position")
    start = clock()
    status = broker.read("B_ENTRY_STATE", order_b)
    while (status is None or not status.terminal) and clock() - start < FILL_WAIT_SECONDS:
        sleep(1.0)
        status = broker.read("B_ENTRY_STATE", order_b)
    if status is None or not status.terminal:
        status = broker.close("B_ENTRY_CLOSE", order_b)
        if status is None:
            return stop("B_ENTRY_CLOSE_UNCONFIRMED", tag=tag_b, order_id=order_b,
                        action="cancel this BUY in the Upstox app, then close any position")
    report.step("B_ENTRY_RESULT", status=status.status, filled=status.filled_quantity,
                avg=status.average_price, waited_s=round(clock() - start, 1))
    if not status.filled_quantity:
        return _verify_flat(broker, report, instrument, stop, done, "LIFECYCLE_OK_ENTRY_NOT_FILLED")
    held = status.filled_quantity
    trigger = tick_down(status.average_price * (1 - TEST_STOP_FRACTION))
    stop_limit = tick_down(trigger * 0.95)
    tag_s = f"{TAG_PREFIX}S{stamp}"
    stop_id, problem = broker.place("B_PLACE_EXCHANGE_STOP", instrument_token=instrument, side="SELL",
                                    quantity=held, order_type="SL", price=stop_limit, trigger_price=trigger, tag=tag_s)
    if problem == "UNKNOWN":
        # A stop may exist: never sell on top of it (that could go short).
        return stop("STOP_OUTCOME_UNKNOWN", tag=tag_s,
                    action=f"find this stop by tag in Upstox; then close the {held} held")
    if stop_id is not None:
        stop_status = broker.close("B_STOP_CLOSE", stop_id)
        if stop_status is None:
            return stop("STOP_CANCEL_UNCONFIRMED", tag=tag_s,
                        action=f"the exchange stop may still be working for {held}; close it in the Upstox app")
        if stop_status.filled_quantity:
            report.step("B_STOP_FILLED_BEFORE_CANCEL", qty=stop_status.filled_quantity)
            held -= stop_status.filled_quantity
    if held <= 0:
        return _verify_flat(broker, report, instrument, stop, done, "ROUND_TRIP_OK_STOPPED_OUT")
    return _flatten(broker, quote, report, instrument, held, stamp, stop, done, entry=status.average_price)


def _verify_flat(broker, report, instrument, stop, done, outcome):
    held = broker.held(instrument)
    working = broker.working_orders(instrument)
    report.step("RECONCILE_BROKER_STATE", held=held, working_orders=None if working is None else len(working))
    if held is None or working is None:
        return stop("RECONCILE_UNREADABLE", action=f"check {instrument} positions and orders in the Upstox app")
    if held != 0 or working:
        return stop("NOT_FLAT", held=held, working=len(working),
                    action=f"close {instrument} in the Upstox app and cancel its working orders NOW")
    return done(outcome)


def _flatten(broker, quote, report, instrument, qty, stamp, stop, done, entry=None, ok_outcome="ROUND_TRIP_OK"):
    """Sell back what the test bought (never more than the broker holds), at most two attempts,
    each attempt closed for certain; then verify the broker position is flat."""
    for attempt, buffer in ((1, EXIT_BUFFER), (2, EXIT_RETRY_BUFFER)):
        held = broker.held(instrument)
        if held is None:
            return stop("EXIT_HOLDING_UNREADABLE", action=f"SELL {qty} of {instrument} in the Upstox app NOW")
        to_sell = min(qty, held)
        if to_sell <= 0:
            return _verify_flat(broker, report, instrument, stop, done, ok_outcome)
        q = quote()
        if not q.bid or q.bid <= 0:
            return stop("EXIT_NO_QUOTE", action=f"SELL {to_sell} of {instrument} in the Upstox app NOW")
        price = tick_down(q.bid * (1 - buffer))
        tag = f"{TAG_PREFIX}X{attempt}{stamp}"
        exit_id, problem = broker.place(f"EXIT_SELL_{attempt}", instrument_token=instrument, side="SELL",
                                        quantity=to_sell, order_type="LIMIT", price=price, trigger_price=0.0, tag=tag)
        if problem == "UNKNOWN":
            return stop("EXIT_OUTCOME_UNKNOWN", tag=tag,
                        action=f"find this SELL by tag in Upstox; then make {instrument} flat")
        if exit_id is None:
            continue                       # rejected: try once more lower, then hand over
        start = broker.clock()
        status = broker.read(f"EXIT_STATE_{attempt}", exit_id)
        while (status is None or not status.terminal) and broker.clock() - start < FILL_WAIT_SECONDS:
            broker.sleep(1.0)
            status = broker.read(f"EXIT_STATE_{attempt}", exit_id)
        if status is None or not status.terminal:
            status = broker.close(f"EXIT_CLOSE_{attempt}", exit_id)
            if status is None:
                return stop("EXIT_CLOSE_UNCONFIRMED", tag=tag,
                            action=f"a SELL may still be working; make {instrument} flat in the Upstox app")
        report.step(f"EXIT_RESULT_{attempt}", status=status.status, filled=status.filled_quantity,
                    avg=status.average_price,
                    points=None if entry is None or not status.filled_quantity else round(status.average_price - entry, 2))
        qty -= status.filled_quantity
        if qty <= 0:
            return _verify_flat(broker, report, instrument, stop, done, ok_outcome)
    return stop("NOT_FLAT_AFTER_TWO_EXITS", qty=qty, action=f"SELL {qty} of {instrument} in the Upstox app NOW")


def live_quote(settings, instrument: str) -> Quote:
    """Read-only: best bid/ask from the Upstox market-quote endpoint."""
    from app.broker.upstox import UpstoxClient
    client = UpstoxClient(settings)
    payload = client._request("GET", "/market-quote/quotes", headers=client._auth_headers(),
                              timeout=(3, 5), params={"instrument_key": instrument})
    data = client._payload_data(payload, expect_list=False)
    row = next(iter(data.values()), {}) if isinstance(data, dict) else {}
    depth = row.get("depth") or {}
    buy, sell = (depth.get("buy") or [{}])[0], (depth.get("sell") or [{}])[0]
    pick = lambda v: float(v) if v not in (None, 0, "0") else None  # noqa: E731
    return Quote(bid=pick(buy.get("price")), ask=pick(sell.get("price")), ltp=pick(row.get("last_price")))


def engine_state(settings) -> tuple[bool, bool, bool]:
    """(engine_running, live_stop_present, engine_open_trade_today)."""
    data = settings.storage.data_path()
    pid_file = data / "RUNNING.pid"
    running = False
    if pid_file.exists():
        try:
            pid = int(pid_file.read_text(encoding="utf-8").strip() or 0)
            import ctypes
            handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid) if pid else 0
            running = bool(handle)
            if handle:
                ctypes.windll.kernel32.CloseHandle(handle)
        except (OSError, ValueError, AttributeError):
            running = True                      # unknown counts as running
    state = data / datetime.now().strftime("%Y-%m-%d") / "live_state.json"
    open_trade = False
    if state.exists():
        try:
            book = json.loads(state.read_text(encoding="utf-8"))
            open_trade = bool(book.get("unknown_entry")) or any(
                t.get("state") in ("OPEN", "PENDING_ENTRY") for t in book.get("trades", []))
        except (OSError, ValueError):
            open_trade = True
    return running, (data / "LIVE_STOP").exists(), open_trade


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("mode", choices=("plan", "simulate", "execute"))
    parser.add_argument("--instrument", required=True)
    parser.add_argument("--max-price", type=float, default=0.0)
    parser.add_argument("--lot", type=int, default=65)
    parser.add_argument("--round-trip", action="store_true")
    parser.add_argument("--bid", type=float, help="simulate only: use this bid instead of a live quote")
    parser.add_argument("--ask", type=float, help="simulate only: use this ask instead of a live quote")
    args = parser.parse_args(argv)

    from app.config.settings import load_settings
    from app.live.orders import OrderError, OrderUncertain, UpstoxOrderClient
    settings = load_settings()
    report = Report(mode=args.mode, instrument=args.instrument)
    running, live_stop, open_trade = engine_state(settings)
    report.step("ENGINE_STATE", engine_running=running, live_stop=live_stop, engine_open_trade=open_trade)

    if args.mode == "simulate" and args.bid and args.ask:
        quote = lambda: Quote(args.bid, args.ask, (args.bid + args.ask) / 2)  # noqa: E731
    else:
        quote = lambda: live_quote(settings, args.instrument)  # noqa: E731

    if args.mode == "plan":
        real = UpstoxOrderClient(settings)
        try:
            q = quote()
            report.step("QUOTE", bid=q.bid, ask=q.ask, ltp=q.ltp)
            report.step("STATIC_IP_REGISTERED", ok=real.registered_ips())
            funds = real.available_funds()
            price = args.max_price or (q.ask or 0)
            report.step("FUNDS_COVER_ONE_LOT", ok=funds >= price * args.lot * 1.01, at_price=price)
            broker = Broker(real, report, time.sleep, time.monotonic)
            report.step("CONFLICT_CHECK", held=broker.held(args.instrument),
                        working_orders=len(broker.working_orders(args.instrument) or []))
        except (OrderError, OrderUncertain) as error:
            report.step("READ_FAILED", error=str(error))
        print("Confirmation phrase for execute:", confirmation_phrase(args.instrument, args.max_price or 0, args.round_trip))
        return 0

    if args.mode == "simulate":
        from app.live.executor import DryRunOrders

        class _ReadOnly:          # simulation never touches the broker, not even reads
            def positions(self):
                return {}
        dry = DryRunOrders(_ReadOnly())
        dry.quote = lambda instrument, side: (quote().ask if side == "BUY" else quote().bid)
        run_sequence(dry, quote, report, instrument=args.instrument, lot=args.lot,
                     max_price=args.max_price or MAX_PREMIUM_HARD, round_trip=args.round_trip, sleep=lambda s: None)
        print(json.dumps({"outcome": report.outcome}))
        return 0 if report.outcome.startswith(("LIFECYCLE_OK", "ROUND_TRIP_OK")) else 1

    # execute
    real = UpstoxOrderClient(settings)
    try:
        ips = real.registered_ips()
        funds_ok = real.available_funds() >= args.max_price * args.lot * 1.01
    except (OrderError, OrderUncertain) as error:
        print(f"Refused: broker read failed ({error})")
        return 2
    errors = guard_errors(instrument=args.instrument, max_price=args.max_price, lot=args.lot,
                          quantity=args.lot, now=datetime.now(), engine_running=running,
                          live_stop=live_stop, engine_open_trade=open_trade, funds_ok=funds_ok, ips_ok=ips)
    if errors:
        print("Refused:\n- " + "\n- ".join(errors))
        return 2
    if not sys.stdin.isatty():
        print("Refused: execute needs an interactive terminal for the typed confirmation")
        return 2
    phrase = confirmation_phrase(args.instrument, args.max_price, args.round_trip)
    print(f"REAL ORDERS. Type exactly:\n  {phrase}")
    if input("> ").strip() != phrase:
        print("Refused: confirmation did not match; nothing was sent")
        return 2
    run_sequence(real, quote, report, instrument=args.instrument, lot=args.lot, max_price=args.max_price,
                 round_trip=args.round_trip)
    out = settings.storage.data_path() / datetime.now().strftime("%Y-%m-%d") / "live_order_test.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({"outcome": report.outcome, "steps": report.steps}, default=str) + "\n")
    print(f"Outcome: {report.outcome} (record: {out})")
    return 0 if report.outcome.startswith(("LIFECYCLE_OK", "ROUND_TRIP_OK")) else 1


if __name__ == "__main__":
    raise SystemExit(main())
