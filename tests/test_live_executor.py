"""Real-order mirror (PAPER_MODE=false), against a fake broker. No network."""

import json
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.config.settings import LiveConfig, Settings, StorageConfig
from app.live import executor as ex
from app.live.orders import OrderError, OrderStatus, OrderUncertain
from app.utils.time_utils import IST

DAY = date(2026, 11, 9)


class FakeOrders:
    """Order book with scripted outcomes. BUY LIMIT fills at its price unless
    `buy_fills` is False; SL waits; SELL fills at its price unless `sell_fills` is False."""

    def __init__(self, funds=28_000.0):
        self.funds = funds
        self.ips = True
        self.held = {}
        self.orders = {}
        self.calls = []
        self.buy_fills = True
        self.sell_fills = True
        self.fail_place = None          # exception to raise on the next place
        self.fill_stop_on_cancel = False

    def place(self, *, instrument_token, side, quantity, order_type, price, trigger_price, tag):
        self.calls.append(("place", side, order_type, quantity, price, trigger_price))
        if self.fail_place is not None:
            error, self.fail_place = self.fail_place, None
            if isinstance(error, OrderUncertain) and getattr(self, "record_anyway", False):
                self._add(instrument_token, side, quantity, order_type, price, trigger_price, tag)
            raise error
        return self._add(instrument_token, side, quantity, order_type, price, trigger_price, tag)

    def _add(self, instrument, side, quantity, order_type, price, trigger, tag):
        order_id = f"O{len(self.orders) + 1}"
        if order_type == "SL":
            state, filled = "trigger pending", 0
        elif side == "BUY":
            state, filled = ("complete", quantity) if self.buy_fills else ("open", 0)
        else:
            state, filled = ("complete", quantity) if self.sell_fills else ("open", 0)
        self.orders[order_id] = dict(order_id=order_id, instrument=instrument, side=side, qty=quantity,
                                     type=order_type, price=price or 100.0, trigger=trigger, tag=tag,
                                     status=state, filled=filled)
        self._hold(instrument, side, filled)
        return order_id

    def _hold(self, instrument, side, qty):
        """Broker holdings follow fills made through the fake (tests may also set `held`)."""
        if qty:
            self.held[instrument] = self.held.get(instrument, 0) + (qty if side == "BUY" else -qty)
            if not self.held[instrument]:
                del self.held[instrument]

    def modify(self, order_id, *, order_type, price, trigger_price, quantity=None):
        self.calls.append(("modify", order_id, price))
        order = self.orders[order_id]
        if order["status"] in ("complete", "rejected", "cancelled"):
            raise OrderError("order already closed")
        order.update(price=price, trigger=trigger_price)
        if order["side"] == "BUY" and price >= getattr(self, "fill_at_or_above", float("inf")):
            order.update(status="complete", filled=order["qty"])
            self._hold(order["instrument"], "BUY", order["qty"])

    def cancel(self, order_id):
        self.calls.append(("cancel", order_id))
        order = self.orders[order_id]
        if order["type"] == "SL" and self.fill_stop_on_cancel:
            order.update(status="complete", filled=order["qty"], price=order["trigger"])
            self._hold(order["instrument"], order["side"], order["qty"])
        elif order["status"] not in ("complete", "rejected", "cancelled"):
            order["status"] = "cancelled"

    def status(self, order_id):
        o = self.orders[order_id]
        return OrderStatus(order_id, o["status"], o["filled"], o["qty"] - o["filled"],
                           o["price"] if o["filled"] else 0.0, "")

    def order_book(self):
        return [{"order_id": o["order_id"], "tag": o["tag"], "transaction_type": o["side"],
                 "status": o["status"], "instrument_token": o["instrument"], "quantity": o["qty"],
                 "filled_quantity": o["filled"], "average_price": o["price"] if o["filled"] else 0.0,
                 "price": o["price"]}
                for o in self.orders.values()]

    def positions(self):
        return dict(self.held)

    def broker_state(self):
        """Entry-time isolation read: same shape as UpstoxOrderClient.broker_state."""
        self.calls.append(("broker_state",))
        if getattr(self, "state_error", None) is not None:
            raise self.state_error
        return ({k: v for k, v in self.held.items() if v},
                [row for row in self.order_book() if row["status"] not in ("complete", "rejected", "cancelled")])

    def registered_ips(self):
        return self.ips

    def available_funds(self):
        return self.funds

    def placed(self, side=None, order_type=None):
        return [c for c in self.calls if c[0] == "place" and (side is None or c[1] == side)
                and (order_type is None or c[2] == order_type)]


class Clock:
    def __init__(self):
        self.now = datetime(2026, 11, 9, 10, 0, tzinfo=IST)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)


def arm_gate(executor, tmp_path, status="PASS", **overrides):
    """rc-.42: a genuinely signed pre-open artifact for the executor's day (throwaway key), so
    every test exercises the real gate verification rather than bypassing it."""
    from app.config.settings import PROJECT_ROOT
    from app.live import preopen
    key_path = tmp_path / "gate.key"
    key = preopen.load_or_create_key(key_path)
    executor.gate_key_path = key_path
    now = executor.clock()
    payload = {"schema": preopen.SCHEMA, "day": now.date().isoformat(),
               "created_at": now.replace(hour=8, minute=50, second=0, microsecond=0).isoformat(),
               "status": status, "checks": {"release": {"ok": status == "PASS", "detail": "test"}},
               "code": preopen.file_hashes(PROJECT_ROOT),
               "reprice_enabled": executor.cfg.entry_reprice_enabled,
               "capital_allocation": executor.cfg.capital_allocation, "paper_mode": False,
               "live_stop_present": False}
    payload.update(overrides)
    path = preopen.artifact_path(executor.settings.storage.data_path(), now.date().isoformat())
    preopen.write_artifact(path, payload, key)
    return path, key


def make(tmp_path, orders=None, gate=True, **live):
    cfg = dict(paper_mode=False, max_lots=2)
    cfg.update(live)
    settings = Settings(live=LiveConfig(**cfg), storage=StorageConfig(data_dir=str(tmp_path)))
    mail = []
    clock = Clock()
    executor = ex.LiveExecutor(settings, orders or FakeOrders(), lambda s, b: mail.append((s, b)), DAY,
                               clock=clock, sleep=lambda seconds: None)
    if gate:
        arm_gate(executor, tmp_path)
    else:
        executor.gate_key_path = tmp_path / "no-gate.key"     # never the machine's real key
    return executor, mail, clock


def paper(pid="P1", lots=2, ask=150.0, bid=149.0, stop=135.0, exit_premium=None):
    contract = SimpleNamespace(instrument_key="NSE_FO|1", trading_symbol="NIFTY 25000 CE",
                               ask_price=ask, bid_price=bid)
    return SimpleNamespace(position_id=pid, contract=contract, lots=lots, quantity=65 * lots,
                           stop_premium=stop, exit_premium=exit_premium)


def enter(executor, position=None):
    executor.on_entry(position or paper())
    executor.step()


def close(executor, exit_premium=160.0, pid="P1", fraction=None):
    executor.on_exit(paper(pid=pid, exit_premium=exit_premium if fraction is None else None,
                           bid=exit_premium), fraction)
    executor.step()


# ----------------------------------------------------------------- paper mode

class Response:
    def __init__(self, body):
        self.status_code, self._body = 200, body

    def json(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class RecordingSession:
    """requests.Session stand-in: answers the read endpoints, records every call."""

    def __init__(self, ip="203.0.113.63", funds=28_000.0, held=()):
        self.proxies, self.calls = {}, []
        self.answers = {"/v2/user/ip": {"primary_ip": ip},
                        "/v2/user/get-funds-and-margin": {"equity": {"available_margin": funds}},
                        "/v2/portfolio/short-term-positions": list(held)}

    def request(self, method, url, **kwargs):
        self.calls.append((method, url))
        path = "/" + url.split("upstox.com/", 1)[1]
        return Response({"status": "success", "data": self.answers.get(path, {})})


def dry(tmp_path, session=None, premium=None, **live):
    from app.live.orders import UpstoxOrderClient
    settings = Settings(storage=StorageConfig(data_dir=str(tmp_path)), upstox_access_token="synthetic",
                        live=LiveConfig(**live))
    session = session or RecordingSession()
    real = UpstoxOrderClient(settings, session=session)
    mail = []
    record = tmp_path / DAY.isoformat() / "dry_orders.json"
    executor = ex.LiveExecutor(settings, ex.DryRunOrders(real, record), lambda s, b: mail.append((s, b)), DAY,
                               clock=Clock(), sleep=lambda seconds: None, dry=True)
    quotes = {"NSE_FO|1": premium}
    executor.premium_source = lambda instrument: quotes.get(instrument)
    executor.quote_source = lambda instrument, side: quotes.get(instrument)   # no spread unless a test sets one
    executor.orders.quote = lambda instrument, side: executor.quote_source(instrument, side)
    return executor, mail, session, quotes


def test_dry_buy_fills_on_the_ask_and_sell_on_the_bid(tmp_path):
    executor, _, _, _ = dry(tmp_path, premium=None)
    book = {"BUY": 151.0, "SELL": 149.0}                            # bid 149 / ask 151
    executor.quote_source = lambda instrument, side: book[side]
    executor.premium_source = lambda instrument: book["SELL"]
    executor.start()
    enter(executor, paper(lots=1, ask=150.0))                       # signal ask 150, live ask now 151
    trade = executor.open_trade()
    assert trade.state == ex.OPEN and trade.entry_price == 151.0    # the fresh ask, never the bid
    book.update(BUY=161.0, SELL=159.0)
    close(executor, exit_premium=160.0)                             # SELL LIMIT 156.8, bid 159
    assert trade.state == ex.CLOSED and trade.sold_value == 65 * 159.0
    book["BUY"] = None                                              # missing side: no fill at all
    assert executor.orders.place(instrument_token="NSE_FO|1", side="BUY", quantity=65,
                                 order_type="LIMIT", price=200.0, tag="t") and \
        executor.orders.orders["DRY-4"]["status"] == "open"


def test_paper_mode_builds_a_dry_run_on_the_same_executor():
    executor = ex.build(Settings(), lambda s, b: None, DAY)
    assert executor.dry and isinstance(executor.orders, ex.DryRunOrders)
    assert executor.status()["mode"] == "DRY RUN"
    assert executor.state_path.name == "live_state_dry.json"
    assert executor.log_path.name == "live_orders_dry.jsonl"
    live = ex.build(Settings(live=LiveConfig(paper_mode=False)), lambda s, b: None, DAY)
    assert not live.dry and live.orders.__class__.__name__ == "UpstoxOrderClient"


def test_dry_run_never_sends_an_order_through_a_whole_trade(tmp_path):
    executor, mail, session, quotes = dry(tmp_path, premium=150.0)
    executor.start()
    enter(executor)
    trade = executor.open_trade()
    assert trade.state == "OPEN" and trade.stop_order_id.startswith("DRY-")
    quotes["NSE_FO|1"] = 160.0
    executor.poll(executor.clock(), 160.0)
    close(executor, exit_premium=160.0)
    assert executor.open_trade() is None and executor.book.trades[0].realised() > 0
    sent = [(m, u) for m, u in session.calls if "api-hft" in u or "/order/" in u]
    assert sent == []                                               # nothing reached an order endpoint
    assert all(m == "GET" for m, _ in session.calls)
    assert mail == []                                               # dry run emails nobody
    kinds = [json.loads(line)["event"] for line in executor.log_path.read_text().splitlines()]
    assert kinds[:4] == ["START", "ENTRY_PLACED", "ENTRY_FILLED", "STOP_PLACED"] and "EXIT_PLACED" in kinds
    assert not (tmp_path / DAY.isoformat() / "live_state.json").exists()


def test_dry_run_reads_static_ip_funds_and_positions_for_real(tmp_path):
    executor, _, session, _ = dry(tmp_path, RecordingSession(ip=""), premium=150.0)
    executor.start()
    assert "NO_STATIC_IP_REGISTERED" in executor.book.halted
    urls = [u for _, u in session.calls]
    assert any(u.endswith("/v2/user/ip") for u in urls)
    assert any(u.endswith("/v2/portfolio/short-term-positions") for u in urls)
    executor2, _, session2, _ = dry(tmp_path / "b", RecordingSession(funds=5_000.0), premium=150.0)
    executor2.start()
    enter(executor2)
    assert executor2.open_trade() is None                           # one lot does not fit Rs 5,000
    assert any(u.endswith("/v2/user/get-funds-and-margin") for _, u in session2.calls)


def test_dry_exchange_stop_triggers_and_a_gap_through_its_limit_does_not_fill(tmp_path):
    executor, _, _, quotes = dry(tmp_path, premium=150.0)
    executor.start()
    enter(executor, paper(lots=1))
    trade = executor.open_trade()
    quotes["NSE_FO|1"] = 140.0                                      # above the trigger: nothing happens
    executor.poll(executor.clock(), 140.0)
    assert executor.open_trade() is trade
    quotes["NSE_FO|1"] = 120.0                                      # gapped below trigger AND limit
    executor.poll(executor.clock(), 120.0)                          # (loss 1,950 < the 3,000 day limit)
    assert executor.open_trade() is trade and trade.remaining == 65
    quotes["NSE_FO|1"] = 140.0                                      # recovers ABOVE the trigger:
    executor.poll(executor.clock(), 140.0)                          # the triggered sell limit fills
    assert executor.open_trade() is None and trade.sold == 65 and trade.sold_value == 65 * 140.0


def test_dry_limit_needs_a_crossing_premium_and_times_out_without_one(tmp_path):
    executor, _, _, quotes = dry(tmp_path, premium=None, entry_reprice_enabled=True)   # no fresh premium
    executor.start()
    enter(executor, paper(lots=1))
    trade = executor.open_trade()
    assert trade.state == ex.PENDING_ENTRY and trade.filled == 0
    quotes["NSE_FO|1"] = 160.0                                      # ran past the 150 limit AND the cap
    executor.poll(executor.clock(), 160.0)
    assert trade.state == ex.PENDING_ENTRY
    for _ in range(5):
        executor.clock.advance(ex.ENTRY_REPRICE_SECONDS)
        executor.poll(executor.clock(), 160.0)
    assert trade.entry_limit == trade.entry_cap == 152.25          # followed only to the cap
    assert trade.state == ex.NOT_FILLED and executor.open_trade() is None
    quotes["NSE_FO|1"] = 149.5
    enter(executor, paper(pid="P2", lots=1))
    assert executor.open_trade().entry_price == 149.5               # fills at the crossing premium


def test_dry_limit_follows_the_ask_within_its_cap(tmp_path):
    executor, _, _, quotes = dry(tmp_path, premium=None, entry_reprice_enabled=True)
    executor.start()
    enter(executor, paper(lots=1))
    trade = executor.open_trade()
    quotes["NSE_FO|1"] = 151.0
    executor.clock.advance(ex.ENTRY_REPRICE_SECONDS)
    executor.poll(executor.clock(), 151.0)                          # repriced to 151
    executor.poll(executor.clock(), 151.0)                          # and filled there
    assert trade.state == ex.OPEN and trade.entry_price == 151.0 and trade.reprices == 1


def test_dry_order_record_failure_blocks_new_entries(tmp_path):
    executor, _, _, _ = dry(tmp_path, premium=150.0)
    executor.start()
    executor.orders.path = tmp_path                                 # a folder: cannot be replaced
    enter(executor, paper(lots=1))
    assert executor.orders.failed == "DRY_RECORD_NOT_SAVED"
    executor.on_entry(paper(pid="P2", lots=1))
    executor.step()
    assert any("dry order record not durable" in b for b in executor.entry_blockers())
    bad = tmp_path / "x" / DAY.isoformat() / "dry_orders.json"
    bad.parent.mkdir(parents=True)
    bad.write_text("{not json", encoding="utf-8")
    assert ex.DryRunOrders(SimpleNamespace(), bad).failed == "DRY_RECORD_UNREADABLE"


def test_pending_entry_that_fills_during_a_restart_is_not_a_false_mismatch(tmp_path):
    executor, _, session, quotes = dry(tmp_path, premium=None)      # no ask: the BUY stays working
    executor.start()
    enter(executor, paper(lots=1))
    assert executor.open_trade().state == ex.PENDING_ENTRY
    again, _, _, again_quotes = dry(tmp_path, session, premium=150.0)   # ask now crosses
    again.start()
    trade = again.open_trade()
    assert again.book.halted == "" and trade.state == ex.OPEN and trade.stop_order_id


def test_dry_run_resumes_its_open_trade_after_a_restart(tmp_path):
    executor, _, session, _ = dry(tmp_path, premium=150.0)
    executor.start()
    enter(executor, paper(lots=1))
    first = executor.open_trade()
    again, _, _, _ = dry(tmp_path, session, premium=150.0)          # same day folder, new process
    notes = again.start()
    trade = again.open_trade()
    assert again.book.halted == "" and any("resumed" in n for n in notes)
    assert trade.stop_order_id == first.stop_order_id and trade.remaining == 65
    again.orders.place(instrument_token="X", side="BUY", quantity=1, order_type="LIMIT", price=1.0, tag="t")
    assert "DRY-3" in again.orders.orders                           # ids keep counting, never reused


def test_dry_market_sell_without_a_price_is_rejected_not_invented():
    orders = ex.DryRunOrders(SimpleNamespace())
    order_id = orders.place(instrument_token="X", side="SELL", quantity=65, order_type="MARKET",
                            price=0.0, tag="t")
    assert orders.status(order_id).status == "rejected"
    assert orders.status("DRY-99").status == "cancelled"            # forgotten after a restart


def test_engine_hook_never_raises_into_the_paper_engine(tmp_path):
    executor, mail, _ = make(tmp_path)
    executor.on_entry(SimpleNamespace(position_id="BROKEN"))        # no contract
    assert "PAPER_ENTRY_NOT_RECORDED" in executor.persist_failed
    assert any("not followed" in s for s, _ in mail)
    executor.on_entry(paper())
    executor.step()
    assert executor.open_trade() is None                             # entries latched closed


def test_paper_mode_is_the_default_setting():
    assert Settings().live.paper_mode is True


def test_paper_mode_is_read_from_env(tmp_path):
    from app.config.settings import load_settings
    env = tmp_path / ".env"
    env.write_text("PAPER_MODE=false\nLIVE_MAX_LOTS=2\nLIVE_DAY_LOSS_LIMIT=3000\n", encoding="utf-8")
    settings = load_settings(env_file=env, environ={})
    assert settings.live.paper_mode is False and settings.live.max_lots == 2
    assert load_settings(env_file=tmp_path / "missing.env", environ={}).live.paper_mode is True


def test_the_engine_hook_only_queues(tmp_path):
    executor, _, _ = make(tmp_path)
    executor.on_entry(paper())
    assert executor.orders.calls == [] and executor.events.qsize() == 1


# ------------------------------------------------------------------- entries

def test_entry_fills_then_exchange_stop_is_placed(tmp_path):
    executor, mail, _ = make(tmp_path)
    enter(executor)
    executor.step()
    buy = executor.orders.placed("BUY")[0]
    assert buy[2:5] == ("LIMIT", 130, 150.0)
    stop = executor.orders.placed("SELL", "SL")[0]
    assert stop[3] == 130 and stop[5] == 135.0 and stop[4] == 128.25    # 5% under the trigger
    trade = executor.open_trade()
    assert trade.state == ex.OPEN and trade.remaining == 130 and trade.entry_price == 150.0
    assert any("BUY filled" in s for s, _ in mail)


def test_two_lots_shrink_when_the_stop_risks_more_than_the_day_limit(tmp_path):
    executor, _, _ = make(tmp_path)
    enter(executor, paper(stop=130.0))                 # 2 lots x Rs 26.5 = Rs 3,445 > 3,000
    assert executor.orders.placed("BUY")[0][3] == 65


def test_lots_are_capped_by_live_max_lots(tmp_path):
    executor, _, _ = make(tmp_path, max_lots=1)
    enter(executor, paper(lots=3))
    assert executor.orders.placed("BUY")[0][3] == 65


def test_lots_shrink_to_fit_the_balance(tmp_path):
    executor, _, _ = make(tmp_path, orders=FakeOrders(funds=15_000))
    enter(executor)                                     # 2 lots = Rs 19,500
    assert executor.orders.placed("BUY")[0][3] == 65


def test_entry_skipped_when_one_lot_does_not_fit(tmp_path):
    executor, mail, _ = make(tmp_path, orders=FakeOrders(funds=5_000))
    enter(executor)
    assert executor.orders.placed() == [] and any("entry skipped" in s for s, _ in mail)


def test_lots_shrink_to_fit_the_day_loss_budget(tmp_path):
    executor, _, _ = make(tmp_path, day_loss_limit=4_000)
    enter(executor, paper(stop=110.0))                  # worst ~Rs 45/unit: 2 lots > 4,000
    assert executor.orders.placed("BUY")[0][3] == 65


def test_no_premium_stop_means_no_live_entry(tmp_path):
    executor, _, _ = make(tmp_path)
    enter(executor, paper(stop=None))
    assert executor.orders.placed() == []


def test_unfilled_entry_is_cancelled_after_the_timeout(tmp_path):
    orders = FakeOrders()
    orders.buy_fills = False
    executor, mail, clock = make(tmp_path, orders=orders)
    enter(executor)
    executor.step()
    assert executor.open_trade().state == ex.PENDING_ENTRY
    clock.advance(25)
    executor.step()
    assert ("cancel", "O1") in orders.calls
    assert executor.book.trades[0].state == ex.NOT_FILLED and executor.open_trade() is None
    assert any("not filled" in s for s, _ in mail)


def test_entry_is_priced_at_the_fresh_live_ask(tmp_path):
    executor, _, _ = make(tmp_path)
    executor.quote_source = lambda instrument, side: 151.0
    enter(executor)
    assert executor.orders.placed("BUY")[0][4] == 151.0
    assert executor.book.trades[0].entry_cap == 152.25              # 150 + 1.5%, ticked down


def test_entry_reprice_sends_the_documented_v3_modify_request():
    """Upstox v3 modify (docs read 12 Nov 2026): PUT api-hft /v3/order/modify; order_id,
    order_type, validity, price and trigger_price required; quantity optional."""
    from app.live.orders import UpstoxOrderClient
    sent = []

    class Session(RecordingSession):
        def request(self, method, url, **kwargs):
            sent.append((method, url, kwargs.get("json")))
            return Response({"status": "success", "data": {"order_id": "O1"}})
    client = UpstoxOrderClient(Settings(upstox_access_token="synthetic"), session=Session())
    client.modify("O1", order_type="LIMIT", price=151.45, trigger_price=0.0)
    method, url, body = sent[0]
    assert (method, url) == ("PUT", "https://api-hft.upstox.com/v3/order/modify")
    assert body == {"order_id": "O1", "order_type": "LIMIT", "validity": "DAY", "price": 151.45,
                    "trigger_price": 0.0}                           # quantity omitted: kept as placed


def test_entry_is_not_chased_beyond_the_slippage_cap(tmp_path):
    executor, _, _ = make(tmp_path)
    executor.quote_source = lambda instrument, side: 153.0         # 2% above the signal's 150
    enter(executor)
    assert executor.orders.placed() == [] and executor.book.trades == []


def test_unfilled_entry_follows_the_ask_within_its_cap_and_fills(tmp_path):
    """12 Nov 09:40: a breakout ran past a 6 s old ask. The BUY now follows it, within the cap."""
    orders = FakeOrders()
    orders.buy_fills, orders.fill_at_or_above = False, 151.50
    executor, _, clock = make(tmp_path, orders=orders, entry_reprice_enabled=True)
    quote = {"ask": 150.0}
    executor.quote_source = lambda instrument, side: quote["ask"]
    enter(executor, paper(lots=1))                                  # 1 lot: the cap is not budget-bound
    quote["ask"] = 151.45
    clock.advance(ex.ENTRY_REPRICE_SECONDS)
    executor.step()
    trade = executor.book.trades[0]
    assert ("modify", "O1", 151.45) in orders.calls and trade.state == ex.PENDING_ENTRY
    quote["ask"] = 156.0                                            # runs past the cap
    clock.advance(ex.ENTRY_REPRICE_SECONDS)
    executor.step()
    assert ("modify", "O1", 152.25) in orders.calls                 # capped, never 156
    executor.step()
    assert trade.state == ex.OPEN and trade.reprices == 2
    assert executor.orders.placed("SELL", "SL")                     # protected once filled


def test_reprices_are_bounded_then_the_entry_is_cancelled(tmp_path):
    orders = FakeOrders()
    orders.buy_fills = False
    executor, _, clock = make(tmp_path, orders=orders, entry_reprice_enabled=True)
    quote = {"ask": 150.0}
    executor.quote_source = lambda instrument, side: quote["ask"]
    enter(executor)
    for _ in range(6):
        quote["ask"] += 0.5
        clock.advance(ex.ENTRY_REPRICE_SECONDS)
        executor.step()
    assert len([c for c in orders.calls if c[0] == "modify"]) == ex.ENTRY_MAX_REPRICES
    assert executor.book.trades[0].state == ex.NOT_FILLED          # 20 s + 2 x 7 s, then cancelled


def test_no_reprice_without_a_fresh_ask_or_when_the_ask_did_not_rise(tmp_path):
    orders = FakeOrders()
    orders.buy_fills = False
    executor, _, clock = make(tmp_path, orders=orders)
    enter(executor)                                                 # no live quote at all
    clock.advance(ex.ENTRY_REPRICE_SECONDS + 1)
    executor.step()
    executor.quote_source = lambda instrument, side: 149.5          # cheaper: the order already covers it
    clock.advance(ex.ENTRY_REPRICE_SECONDS + 1)
    executor.step()
    assert not [c for c in orders.calls if c[0] == "modify"]


def test_a_refused_reprice_is_counted_and_never_loops(tmp_path):
    orders = FakeOrders()
    orders.buy_fills = False
    executor, _, clock = make(tmp_path, orders=orders, entry_reprice_enabled=True)
    executor.quote_source = lambda instrument, side: 151.0
    enter(executor)

    def refuse(order_id, **kwargs):
        orders.calls.append(("modify", order_id, kwargs["price"]))
        raise OrderUncertain("modify timed out")
    orders.modify = refuse
    executor.quote_source = lambda instrument, side: 152.0
    for _ in range(5):
        clock.advance(ex.ENTRY_REPRICE_SECONDS)
        executor.step()
    assert len([c for c in orders.calls if c[0] == "modify"]) == ex.ENTRY_MAX_REPRICES
    assert executor.book.trades[0].entry_limit == 151.0            # unknown outcome: never assumed


def test_the_reprice_cap_comes_down_to_what_the_day_budget_allows(tmp_path):
    executor, _, _ = make(tmp_path, max_lots=1, day_loss_limit=1_500)
    enter(executor, paper(lots=1, ask=150.0, stop=136.0))
    # To the 129.20 stop limit one lot risks ~1,420 at 150 and ~1,566 at the 152.25 cap:
    # the entry is unchanged, but the cap is lowered until the risk still fits 1,500.
    trade = executor.book.trades[0]
    assert executor.orders.placed("BUY")[0][3:5] == (65, 150.0)
    assert 150.0 < trade.entry_cap < 152.25
    from app.positions.charges import BUY, SELL, order_charges
    s = executor.settings
    worst = lambda p: (p - 129.2) * 65 + order_charges(p, 65, BUY, s) + order_charges(129.2, 65, SELL, s)
    assert worst(trade.entry_cap) <= 1_500 < worst(trade.entry_cap + ex.TICK)


def test_an_entry_that_filled_nothing_does_not_use_a_trade(tmp_path):
    orders = FakeOrders()
    orders.buy_fills = False
    executor, _, clock = make(tmp_path, orders=orders, max_trades_per_day=1)
    enter(executor)
    clock.advance(60)
    executor.step()
    assert executor.book.trades[0].state == ex.NOT_FILLED
    orders.buy_fills = True
    enter(executor, paper(pid="P2"))
    assert executor.open_trade() is not None                       # the one real trade is still allowed
    close(executor, pid="P2")
    enter(executor, paper(pid="P3"))
    assert len(executor.orders.placed("BUY")) == 2                 # then the cap holds


def test_unfilled_attempts_are_capped_one_above_the_trade_limit(tmp_path):
    orders = FakeOrders()
    orders.buy_fills = False
    executor, _, clock = make(tmp_path, orders=orders, max_trades_per_day=1)
    for pid in ("P1", "P2", "P3"):
        enter(executor, paper(pid=pid))
        clock.advance(60)
        executor.step()
    assert len(orders.placed("BUY")) == 1 + ex.EXTRA_UNFILLED_ATTEMPTS


def test_a_record_from_before_repricing_loads_and_never_reprices(tmp_path):
    orders = FakeOrders()
    orders.buy_fills = False
    executor, _, clock = make(tmp_path, orders=orders)
    enter(executor)
    saved = json.loads(executor.state_path.read_text(encoding="utf-8"))
    for key in ("entry_cap", "reprices", "priced_at"):
        del saved["trades"][0][key]
    executor.state_path.write_text(json.dumps(saved), encoding="utf-8")
    again, _, _ = make(tmp_path, orders=orders)
    again.quote_source = lambda instrument, side: 151.0
    again.clock.now = clock.now + timedelta(seconds=ex.ENTRY_REPRICE_SECONDS)
    again.step()
    assert not again.book.halted and not [c for c in orders.calls if c[0] == "modify"]


def test_rejected_entry_is_reported_and_static_ip_rejection_halts(tmp_path):
    orders = FakeOrders()
    orders.fail_place = OrderError("HTTP 403 UDAPI1154 static IP restriction")
    executor, mail, _ = make(tmp_path, orders=orders)
    enter(executor)
    assert executor.book.trades == [] and "STATIC_IP" in executor.book.halted
    assert any("entry rejected" in s for s, _ in mail)


def test_stale_entry_is_not_chased(tmp_path, monkeypatch):
    executor, _, _ = make(tmp_path)
    executor.on_entry(paper())
    monkeypatch.setattr(ex, "ENTRY_MAX_DELAY_SECONDS", -1)
    executor.step()
    assert executor.orders.placed() == []


def test_kill_switch_file_blocks_new_entries(tmp_path):
    executor, _, _ = make(tmp_path)
    (tmp_path / "LIVE_STOP").write_text("", encoding="utf-8")
    enter(executor)
    assert executor.orders.placed() == []


def test_live_stop_blocks_entries_but_never_exits_stops_or_day_limits(tmp_path):
    """13 Nov brief: LIVE_STOP disables NEW entries only; protection keeps working."""
    executor, _, _ = make(tmp_path, max_lots=1)
    enter(executor, paper(lots=1))
    trade = executor.open_trade()
    stop_id = trade.stop_order_id
    assert trade.state == ex.OPEN and stop_id                                  # exchange stop in place
    (tmp_path / "LIVE_STOP").write_text("", encoding="utf-8")
    enter(executor, paper(pid="P2", lots=1))                                   # a new entry: refused
    assert len(executor.orders.placed("BUY")) == 1
    executor.poll(executor.clock(), 151.0)                                     # monitoring continues
    assert executor.open_trade() is trade and not executor.book.halted
    close(executor, exit_premium=160.0)                                        # paper exit still mirrored
    calls = executor.orders.calls
    assert trade.state == ex.CLOSED and ("cancel", stop_id) in calls
    assert calls.index(("cancel", stop_id)) < len(calls) - 1                   # stop cancelled BEFORE the sell


def test_live_stop_never_blocks_the_day_loss_limit(tmp_path):
    executor, _, _ = make(tmp_path, max_lots=1, day_loss_limit=1_500)
    enter(executor, paper(lots=1, stop=140.0))
    assert executor.open_trade() is not None
    (tmp_path / "LIVE_STOP").write_text("", encoding="utf-8")
    executor.poll(executor.clock(), 125.0)                                     # about -1,625 unrealised
    assert "DAY_LOSS_LIMIT" in executor.book.done and executor.open_trade() is None


def test_live_stop_never_blocks_restart_reconciliation(tmp_path):
    orders = FakeOrders()
    executor, _, _ = make(tmp_path, orders=orders, max_lots=1)
    enter(executor, paper(lots=1))
    (tmp_path / "LIVE_STOP").write_text("", encoding="utf-8")
    again, _, _ = make(tmp_path, orders=orders, max_lots=1)
    notes = again.start()
    assert any("resumed" in n for n in notes) and again.open_trade() is not None
    assert "LIVE_STOP file present" in again.entry_blockers()


def test_reprice_with_a_partial_fill_protects_exactly_the_filled_units(tmp_path):
    """Partial fill, reprice, then timeout: the remainder is cancelled for certain and the
    exchange stop covers only what filled."""
    orders = FakeOrders()
    orders.buy_fills = False
    executor, _, clock = make(tmp_path, orders=orders, max_lots=1, entry_reprice_enabled=True)
    executor.quote_source = lambda instrument, side: 151.0
    enter(executor, paper(lots=1))
    order = orders.orders["O1"]
    order["filled"] = 25
    orders._hold(order["instrument"], "BUY", 25)
    for _ in range(6):
        clock.advance(ex.ENTRY_REPRICE_SECONDS)
        executor.step()
    trade = executor.book.trades[0]
    assert ("cancel", "O1") in orders.calls and trade.state == ex.OPEN and trade.remaining == 25
    stops = orders.placed("SELL", "SL")
    assert stops and stops[-1][3] == 25


def test_modify_refused_because_the_order_filled_is_settled_as_a_fill(tmp_path):
    orders = FakeOrders()
    orders.buy_fills = False
    executor, _, clock = make(tmp_path, orders=orders, max_lots=1, entry_reprice_enabled=True)
    executor.quote_source = lambda instrument, side: 151.0
    enter(executor, paper(lots=1))
    real_modify = orders.modify

    def filled_first(order_id, **kwargs):
        o = orders.orders[order_id]
        o.update(status="complete", filled=o["qty"])
        orders._hold(o["instrument"], "BUY", o["qty"])
        return real_modify(order_id, **kwargs)            # raises: order already closed
    orders.modify = filled_first
    executor.quote_source = lambda instrument, side: 152.0
    clock.advance(ex.ENTRY_REPRICE_SECONDS)
    executor.step()
    executor.step()
    trade = executor.book.trades[0]
    assert trade.state == ex.OPEN and trade.stop_order_id and not executor.book.halted


def test_unconfirmed_entry_cancel_halts_new_entries_and_keeps_checking(tmp_path):
    orders = FakeOrders()
    orders.buy_fills = False
    executor, _, clock = make(tmp_path, orders=orders, max_lots=1)
    enter(executor, paper(lots=1))
    orders.cancel = lambda order_id: orders.calls.append(("cancel", order_id))   # never takes effect
    clock.advance(60)
    executor.step()
    assert "ENTRY_CANCEL_UNCONFIRMED" in executor.book.halted
    trade = executor.book.trades[0]
    assert trade.state == ex.PENDING_ENTRY                                     # not assumed cancelled
    o = orders.orders["O1"]
    o.update(status="complete", filled=o["qty"])                               # it filled after all
    orders._hold(o["instrument"], "BUY", o["qty"])
    executor.step()
    assert trade.state == ex.OPEN and trade.stop_order_id                      # found and protected


def test_max_trades_per_day(tmp_path):
    executor, _, _ = make(tmp_path, max_trades_per_day=1)
    enter(executor)
    close(executor)
    enter(executor, paper(pid="P2"))
    assert len(executor.orders.placed("BUY")) == 1


# --------------------------------------------------------------------- exits

def test_exit_cancels_the_stop_then_sells(tmp_path):
    executor, mail, _ = make(tmp_path)
    enter(executor)
    close(executor, exit_premium=160.0)
    cancel_at = executor.orders.calls.index(("cancel", "O2"))
    sell_at = executor.orders.calls.index(executor.orders.placed("SELL", "LIMIT")[0])
    assert cancel_at < sell_at
    trade = executor.book.trades[0]
    assert trade.state == ex.CLOSED and trade.remaining == 0
    assert trade.sold_value == pytest.approx(130 * 156.8)            # 2% under 160, tick-rounded
    assert trade.realised() == pytest.approx(130 * 6.8 - trade.charges)
    assert any("position closed" in s for s, _ in mail)


def test_stop_that_fills_during_the_cancel_is_never_sold_twice(tmp_path):
    executor, _, _ = make(tmp_path)
    enter(executor)
    executor.orders.fill_stop_on_cancel = True
    close(executor)
    assert executor.orders.placed("SELL", "LIMIT") == []
    assert executor.book.trades[0].state == ex.CLOSED


def test_exchange_stop_fill_is_booked_by_the_poll(tmp_path):
    executor, mail, _ = make(tmp_path)
    enter(executor)
    stop = executor.orders.orders["O2"]
    stop.update(status="complete", filled=130, price=129.0)
    executor.step()
    trade = executor.book.trades[0]
    assert trade.state == ex.CLOSED and trade.realised() < 0
    close(executor)                                      # paper exit later: nothing left to sell
    assert executor.orders.placed("SELL", "LIMIT") == []


def test_lost_stop_is_replaced(tmp_path):
    executor, _, _ = make(tmp_path)
    enter(executor)
    executor.orders.orders["O2"]["status"] = "rejected"
    executor.step()
    assert len(executor.orders.placed("SELL", "SL")) == 2
    assert executor.open_trade().stop_order_id == "O3"


def test_exit_that_will_not_fill_is_repriced_then_escalated(tmp_path):
    executor, mail, _ = make(tmp_path)
    enter(executor)
    executor.orders.sell_fills = False
    close(executor, exit_premium=160.0)
    sells = executor.orders.placed("SELL", "LIMIT")
    assert [s[4] for s in sells] == [156.8, 141.1]
    assert "EXIT_NOT_FILLED" in executor.book.halted
    assert any("EXIT NOT FILLED" in s for s, _ in mail)


def test_partial_exit_sells_whole_lots_and_protects_the_rest(tmp_path):
    executor, _, _ = make(tmp_path)
    enter(executor)
    close(executor, exit_premium=170.0, fraction=0.5)
    trade = executor.open_trade()
    assert trade.remaining == 65 and trade.sold == 65
    assert executor.orders.placed("SELL", "SL")[-1][3] == 65


def test_partial_exit_of_one_lot_waits_for_the_final_exit(tmp_path):
    executor, _, _ = make(tmp_path, max_lots=1)
    enter(executor)
    close(executor, exit_premium=170.0, fraction=0.5)
    assert executor.open_trade().remaining == 65 and executor.orders.placed("SELL", "LIMIT") == []


def test_exit_while_entry_pending_cancels_the_buy(tmp_path):
    orders = FakeOrders()
    orders.buy_fills = False
    executor, _, _ = make(tmp_path, orders=orders)
    enter(executor)
    close(executor)
    assert ("cancel", "O1") in orders.calls and executor.book.trades[0].state == ex.NOT_FILLED
    assert orders.placed("SELL") == []


# ---------------------------------------------------------------- day limits

def test_day_loss_limit_closes_and_ends_the_day(tmp_path):
    executor, mail, _ = make(tmp_path, day_loss_limit=3_000)
    enter(executor)
    executor.premium_source = lambda instrument: 126.0       # -24 x 130 = -3,120
    executor.step()
    assert executor.book.trades[0].state == ex.CLOSED and "DAY_LOSS_LIMIT" in executor.book.done
    enter(executor, paper(pid="P2"))
    assert len(executor.orders.placed("BUY")) == 1
    assert any("day finished" in s for s, _ in mail)


def test_day_profit_lock_closes_and_ends_the_day(tmp_path):
    executor, _, _ = make(tmp_path, day_profit_lock=5_000)
    enter(executor)
    executor.premium_source = lambda instrument: 190.0       # +40 x 130 = +5,200
    executor.step()
    assert executor.book.trades[0].state == ex.CLOSED and "DAY_PROFIT_LOCK" in executor.book.done


def test_realised_loss_shrinks_the_next_entry(tmp_path):
    executor, _, _ = make(tmp_path, day_loss_limit=3_000, max_trades_per_day=3)
    enter(executor)
    close(executor, exit_premium=146.0)                      # about -1,000 with charges
    enter(executor, paper(pid="P2"))                         # 2 lots would risk > remaining budget
    buys = executor.orders.placed("BUY")
    assert len(buys) == 2 and buys[-1][3] == 65
    close(executor, exit_premium=140.0, pid="P2")            # about -2,000 lost now
    enter(executor, paper(pid="P3"))                         # even 1 lot no longer fits
    assert len(executor.orders.placed("BUY")) == 2


# ----------------------------------------------------------------- uncertainty

def test_uncertain_place_is_resolved_by_tag(tmp_path):
    orders = FakeOrders()
    orders.fail_place = OrderUncertain("timed out")
    orders.record_anyway = True
    executor, _, _ = make(tmp_path, orders=orders)
    enter(executor)
    assert len(orders.placed("BUY")) == 1 and executor.open_trade() is not None
    assert not executor.book.halted


def test_unresolved_place_halts_and_never_resends(tmp_path):
    orders = FakeOrders()
    orders.fail_place = OrderUncertain("timed out")
    executor, mail, _ = make(tmp_path, orders=orders)
    enter(executor)
    assert len(orders.placed("BUY")) == 1 and "ORDER_OUTCOME_UNKNOWN" in executor.book.halted
    assert any("new entries stopped" in s for s, _ in mail)


def test_halt_never_blocks_an_exit(tmp_path):
    executor, _, _ = make(tmp_path)
    enter(executor)
    executor.halt("TEST")
    close(executor)
    assert executor.book.trades[0].state == ex.CLOSED


# -------------------------------------------------------------------- restart

def test_restart_resumes_a_matching_position(tmp_path):
    executor, _, _ = make(tmp_path)
    enter(executor)
    orders = executor.orders
    orders.held = {"NSE_FO|1": 130}
    again, _, _ = make(tmp_path, orders=orders)
    notes = again.start()
    assert again.open_trade().remaining == 130 and any("resumed" in n for n in notes)
    assert not again.book.halted


def test_restart_with_a_mismatched_broker_position_halts(tmp_path):
    executor, _, _ = make(tmp_path)
    enter(executor)
    executor.orders.held = {"NSE_FO|1": 65}
    again, _, _ = make(tmp_path, orders=executor.orders)
    again.start()
    assert "POSITION_MISMATCH" in again.book.halted


def test_restart_after_the_stop_filled_books_the_close(tmp_path):
    executor, _, _ = make(tmp_path)
    enter(executor)
    executor.orders.orders["O2"].update(status="complete", filled=130, price=129.0)
    executor.orders.held = {}
    again, _, _ = make(tmp_path, orders=executor.orders)
    again.start()
    assert again.book.trades[0].state == ex.CLOSED and not again.book.halted


def test_owner_manual_positions_are_left_alone(tmp_path):
    orders = FakeOrders()
    orders.held = {"NSE_FO|999": 65}
    executor, _, _ = make(tmp_path, orders=orders)
    notes = executor.start()
    assert any("left alone" in n for n in notes) and not executor.book.halted
    assert orders.placed() == []


def test_no_static_ip_halts_at_start(tmp_path):
    orders = FakeOrders()
    orders.ips = False
    executor, _, _ = make(tmp_path, orders=orders)
    executor.start()
    assert "NO_STATIC_IP" in executor.book.halted


def test_damaged_state_file_halts(tmp_path):
    folder = tmp_path / DAY.isoformat()
    folder.mkdir()
    (folder / "live_state.json").write_text("{not json", encoding="utf-8")
    executor, _, _ = make(tmp_path)
    assert "STATE_UNREADABLE" in executor.book.halted


def test_every_order_event_is_logged(tmp_path):
    executor, _, _ = make(tmp_path)
    enter(executor)
    close(executor)
    rows = [json.loads(line) for line in
            (tmp_path / DAY.isoformat() / "live_orders.jsonl").read_text(encoding="utf-8").splitlines()]
    kinds = [r["event"] for r in rows]
    assert kinds[:3] == ["ENTRY_PLACED", "ENTRY_FILLED", "STOP_PLACED"] and "SOLD" in kinds


def test_drain_finishes_queued_exits(tmp_path):
    executor, _, _ = make(tmp_path)
    enter(executor)
    executor.on_exit(paper(exit_premium=160.0))
    assert executor.drain(5) is True
    assert executor.book.trades[0].state == ex.CLOSED


# ------------------------------------------------------------- runner wiring

def test_runner_builds_a_dry_run_in_paper_mode_and_real_orders_otherwise(tmp_path):
    from unittest.mock import Mock
    from app.engine.runner import Runner
    paper_runner = Runner(Settings(storage=StorageConfig(data_dir=str(tmp_path))), Mock())
    assert paper_runner.live.dry and paper_runner.engine.live is paper_runner.live
    assert isinstance(paper_runner.live.orders, ex.DryRunOrders)
    live_settings = Settings(storage=StorageConfig(data_dir=str(tmp_path)),
                             live=LiveConfig(paper_mode=False))
    live_runner = Runner(live_settings, Mock())
    assert isinstance(live_runner.live, ex.LiveExecutor)
    assert live_runner.engine.live is live_runner.live
    assert live_runner.live.orders.__class__.__name__ == "UpstoxOrderClient"


def test_validation_only_never_starts_or_latches_the_mirror():
    """A pre-session check (main.py validation) must not reconcile or halt the day's record."""
    import inspect
    from app.engine.runner import Runner
    source = inspect.getsource(Runner.validate)
    guard, start = source.index("elif not connect_feed:"), source.index("self.live.start()")
    assert guard < start


# ------------------------------------------------------ protection after exits

def test_rejected_exit_puts_the_exchange_stop_back(tmp_path):
    executor, mail, _ = make(tmp_path)
    enter(executor)
    real_place = executor.orders.place

    def refuse_sells(**order):
        if order["side"] == "SELL" and order["order_type"] != "SL":
            raise OrderError("HTTP 400 price band")
        return real_place(**order)
    executor.orders.place = refuse_sells
    close(executor)
    trade = executor.open_trade()
    assert trade.remaining == 130 and trade.stop_order_id                 # protected again
    assert "EXIT_NOT_FILLED" in executor.book.halted
    assert any("EXIT NOT FILLED" in s for s, _ in mail)


def test_stuck_exit_is_not_doubled_by_a_new_stop(tmp_path):
    executor, _, _ = make(tmp_path)
    enter(executor)
    executor.orders.sell_fills = False
    real_cancel = executor.orders.cancel

    def cancel_ignores_sells(order_id):
        if executor.orders.orders[order_id]["type"] == "SL":
            real_cancel(order_id)
    executor.orders.cancel = cancel_ignores_sells
    close(executor)
    assert "EXIT_ORDER_STUCK" in executor.book.halted
    assert len(executor.orders.placed("SELL", "SL")) == 1                 # no second seller


def test_unknown_entry_outcome_is_reported_and_never_resent(tmp_path):
    orders = FakeOrders()
    orders.fail_place = OrderUncertain("timed out")
    executor, mail, _ = make(tmp_path, orders=orders)
    enter(executor)
    assert any("ORDER OUTCOME UNKNOWN" in s for s, _ in mail)
    assert len(orders.placed("BUY")) == 1 and executor.book.trades == []


def test_static_ip_response_with_empty_fields_counts_as_none():
    from app.live.orders import UpstoxOrderClient
    client = UpstoxOrderClient(Settings())
    client._call = lambda method, url, **kw: {"primary_ip": None, "secondary_ip": ""}
    assert client.registered_ips() is False
    client._call = lambda method, url, **kw: {"primary_ip": "203.0.113.7"}
    assert client.registered_ips() is True


# ------------------------------------------------------ Codex round 1 (7 Nov)

def test_a_failed_state_write_never_stops_the_worker_and_closes_entries(tmp_path, monkeypatch):
    executor, mail, _ = make(tmp_path)
    enter(executor)

    def disk_full(*args, **kwargs):
        raise OSError("disk full")
    monkeypatch.setattr(ex.Path, "write_text", disk_full)
    executor.halt("TEST_HALT")                            # must not raise
    close(executor)                                       # exit still reaches the broker
    assert executor.book.trades[0].state == ex.CLOSED
    assert "STATE_WRITE_FAILED" in executor.persist_failed
    assert any("state not saved" in s for s, _ in mail)
    monkeypatch.undo()
    executor.book.halted = ""
    assert any("record not durable" in b for b in executor.entry_blockers())


def test_a_stuck_exit_is_remembered_and_never_sold_twice(tmp_path):
    executor, mail, _ = make(tmp_path, day_loss_limit=3_000)
    enter(executor)
    executor.orders.sell_fills = False
    real_cancel = executor.orders.cancel

    def cancel_ignores_sells(order_id):
        if executor.orders.orders[order_id]["type"] == "SL":
            real_cancel(order_id)
    executor.orders.cancel = cancel_ignores_sells
    executor.premium_source = lambda instrument: 120.0    # loss limit breached
    executor.step()
    trade = executor.open_trade()
    stuck = trade.exit_order_id
    assert stuck and "EXIT_ORDER_STUCK" in executor.book.halted
    sells = len(executor.orders.placed("SELL", "LIMIT"))
    for _ in range(3):                                    # limit still breached on later polls
        executor.step()
    close(executor)                                       # and the paper exit arrives
    assert len(executor.orders.placed("SELL", "LIMIT")) == sells
    executor.orders.orders[stuck].update(status="complete", filled=130, price=118.0)
    executor.step()
    assert executor.book.trades[0].state == ex.CLOSED and executor.book.trades[0].sold == 130


def test_a_stop_that_ends_partly_filled_is_replaced_for_the_rest(tmp_path):
    executor, _, _ = make(tmp_path)
    enter(executor)
    executor.orders.orders["O2"].update(status="cancelled", filled=65, price=134.0)
    executor.step()
    trade = executor.open_trade()
    assert trade.remaining == 65 and trade.stop_order_id == "O3"
    assert executor.orders.placed("SELL", "SL")[-1][3] == 65


# ------------------------------------------- 8 Nov audit: U1 / U2 / U4 regressions

def working(orders, side="SELL"):
    """Orders still able to sell at the exchange (stops and exits)."""
    return [o for o in orders.orders.values() if o["side"] == side
            and o["status"] not in ("complete", "rejected", "cancelled")]


def poll_until(executor, clock, seconds, step=2.0):
    for _ in range(int(seconds / step)):
        clock.advance(step)
        executor.step()


def test_u1_exit_lost_on_a_network_blip_is_retried_once_proven_absent(tmp_path):
    """The audit reproduction: the sell never reached the broker and the order book
    did not show it. Before: OPEN, no stop, never retried. Now: retried, closed."""
    orders = FakeOrders()
    executor, mail, clock = make(tmp_path, orders)
    enter(executor)
    orders.fail_place = OrderUncertain("POST place connection failed")
    close(executor)
    trade = executor.open_trade()
    assert trade.exit_pending and trade.exit_unknown_tag           # remembered, not dropped
    assert working(orders) == []                                  # and nothing sent twice meanwhile
    poll_until(executor, clock, 10)
    assert executor.book.trades[0].state == ex.CLOSED and orders.held == {}
    assert len([o for o in orders.orders.values() if o["type"] == "LIMIT" and o["side"] == "SELL"
                and o["status"] == "complete"]) == 1
    assert any("EXIT NOT FILLED" in s for s, _ in mail)


def test_u1_unknown_sell_that_did_reach_the_broker_is_adopted_never_doubled(tmp_path):
    orders = FakeOrders()
    orders.sell_fills = False
    executor, _, clock = make(tmp_path, orders)
    enter(executor)
    orders.fail_place, orders.record_anyway = OrderUncertain("timed out"), True
    book = orders.order_book

    def book_down():
        raise OrderUncertain("book timed out")
    orders.order_book = book_down
    close(executor)                                               # tag lookup fails: unknown
    orders.order_book = book
    sells = len(orders.placed("SELL", "LIMIT"))
    executor.step()                                               # found by its tag: adopted
    trade = executor.open_trade()
    assert trade.exit_order_id and not trade.exit_unknown_tag
    order = orders.orders[trade.exit_order_id]
    order.update(status="complete", filled=order["qty"])
    orders.held = {}
    poll_until(executor, clock, 40)
    assert executor.book.trades[0].state == ex.CLOSED
    assert len(orders.placed("SELL", "LIMIT")) == sells           # no second sell ever sent


def test_u1_broker_unreachable_at_exit_keeps_the_stop_in_place(tmp_path):
    orders = FakeOrders()
    executor, _, clock = make(tmp_path, orders)
    enter(executor)
    stop_id = executor.open_trade().stop_order_id
    real_positions = orders.positions

    def positions_down():
        raise OrderUncertain("connection failed")
    orders.positions = positions_down
    close(executor)
    poll_until(executor, clock, 20)
    assert orders.orders[stop_id]["status"] == "trigger pending"  # protected throughout
    assert ("cancel", stop_id) not in orders.calls
    orders.positions = real_positions                             # network back
    poll_until(executor, clock, 40)
    assert executor.book.trades[0].state == ex.CLOSED and orders.held == {}


def test_u2_exit_after_an_unconfirmed_stop_cancel_is_retried(tmp_path):
    """The audit reproduction: stop cancel/status timed out. Before: the paper exit
    was dropped for good. Now: the stop protects meanwhile and the exit is retried."""
    orders = FakeOrders()
    executor, _, clock = make(tmp_path, orders)
    enter(executor)
    real_cancel, real_status = orders.cancel, orders.status

    def cancel_down(order_id):
        raise OrderUncertain("cancel timed out")

    def status(order_id):
        if orders.orders[order_id]["type"] == "SL":
            raise OrderUncertain("status timed out")
        return real_status(order_id)
    orders.cancel, orders.status = cancel_down, status
    close(executor)
    trade = executor.open_trade()
    assert trade.exit_pending and trade.stop_order_id and working(orders)[0]["type"] == "SL"
    orders.cancel, orders.status = real_cancel, real_status       # network back
    poll_until(executor, clock, 40)
    assert executor.book.trades[0].state == ex.CLOSED and orders.held == {}
    assert working(orders) == []


def test_u2_stop_still_working_after_cancel_is_never_sold_over(tmp_path):
    orders = FakeOrders()
    executor, _, clock = make(tmp_path, orders)
    enter(executor)
    real_cancel = orders.cancel
    orders.cancel = lambda order_id: None                         # cancel ignored by the exchange
    close(executor)
    assert orders.placed("SELL", "LIMIT") == []                   # two sellers never at once
    orders.cancel = real_cancel
    poll_until(executor, clock, 40)
    assert executor.book.trades[0].state == ex.CLOSED and orders.held == {}


def test_u2_refused_sells_restore_the_stop_back_off_and_reprice_until_sold(tmp_path):
    orders = FakeOrders()
    executor, _, clock = make(tmp_path, orders)
    enter(executor)
    real_place, refusals = orders.place, [4]

    def refuse_some(**order):
        if order["side"] == "SELL" and order["order_type"] != "SL" and refusals[0] > 0:
            refusals[0] -= 1
            orders.calls.append(("place", order["side"], order["order_type"], order["quantity"],
                                 order["price"], order["trigger_price"]))
            raise OrderError("HTTP 400 price band")
        return real_place(**order)
    orders.place = refuse_some
    close(executor, exit_premium=160.0)
    trade = executor.open_trade()
    assert trade.stop_order_id and working(orders)[0]["type"] == "SL"   # protected between tries
    poll_until(executor, clock, 40)
    assert executor.book.trades[0].state == ex.CLOSED and orders.held == {}
    limits = [c[4] for c in orders.placed("SELL", "LIMIT")]
    assert limits[0] == 156.8 and limits[2] < limits[0]                # each retry starts lower


def test_pending_exit_survives_a_restart(tmp_path):
    orders = FakeOrders()
    executor, _, _ = make(tmp_path, orders)
    enter(executor)
    real_place = orders.place

    def refuse_sells(**order):
        if order["side"] == "SELL" and order["order_type"] != "SL":
            raise OrderError("HTTP 400 refused")
        return real_place(**order)
    orders.place = refuse_sells
    close(executor)
    orders.place = real_place
    again, _, clock = make(tmp_path, orders=orders)               # process restarted
    assert again.open_trade().exit_pending
    again.start()
    poll_until(again, clock, 40)
    assert again.book.trades[0].state == ex.CLOSED and orders.held == {}


def test_broker_flat_closes_the_record_without_ever_selling(tmp_path):
    orders = FakeOrders()
    executor, _, clock = make(tmp_path, orders)
    enter(executor)
    orders.held = {}                                              # sold in the Upstox app
    close(executor)
    poll_until(executor, clock, 40)
    assert executor.book.trades[0].state == ex.CLOSED
    assert orders.placed("SELL") == [orders.placed("SELL", "SL")[0]]        # only the entry stop
    assert working(orders) == []                                            # and it is cancelled
    assert executor.book.halted                                             # new entries stopped
    rows = (tmp_path / DAY.isoformat() / "live_orders.jsonl").read_text(encoding="utf-8")
    assert "broker shows flat" in rows
    trade = executor.book.trades[0]
    assert trade.sold == 0 and trade.sold_value == 0.0                      # no invented sale price
    assert "proceeds unknown" in trade.note


def test_exit_never_sells_more_than_the_broker_holds(tmp_path):
    orders = FakeOrders()
    executor, _, _ = make(tmp_path, orders)
    enter(executor)
    orders.held = {"NSE_FO|1": 65}                                # one lot sold by hand
    close(executor)
    assert [c[3] for c in orders.placed("SELL", "LIMIT")] == [65]


def test_u4_live_position_without_its_paper_position_is_closed(tmp_path):
    orders = FakeOrders()
    executor, mail, clock = make(tmp_path, orders)
    enter(executor)
    executor.paper_open = lambda pid: None                        # unknown: never acted on
    poll_until(executor, clock, 30)
    executor.paper_open = lambda pid: True
    poll_until(executor, clock, 30)
    assert executor.open_trade() is not None and orders.placed("SELL", "LIMIT") == []
    executor.paper_open = lambda pid: False                       # paper position gone
    clock.advance(2)
    executor.step()
    assert orders.placed("SELL", "LIMIT") == []                   # grace for an exit in flight
    poll_until(executor, clock, 20)
    assert executor.book.trades[0].state == ex.CLOSED
    assert any("no paper position" in s for s, _ in mail)


def test_u4_close_all_flattens_through_retries(tmp_path):
    orders = FakeOrders()
    executor, _, clock = make(tmp_path, orders)
    executor.sleep = clock.advance
    enter(executor)
    real_place, refusals = orders.place, [2]

    def refuse_some(**order):
        if order["side"] == "SELL" and order["order_type"] != "SL" and refusals[0] > 0:
            refusals[0] -= 1
            raise OrderError("HTTP 400")
        return real_place(**order)
    orders.place = refuse_some
    assert executor.close_all("ENGINE_SHUTDOWN", timeout=30) is True
    assert executor.book.trades[0].state == ex.CLOSED and orders.held == {}


def test_u4_close_all_cancels_a_pending_buy(tmp_path):
    orders = FakeOrders()
    orders.buy_fills = False
    executor, _, _ = make(tmp_path, orders)
    enter(executor)
    assert executor.close_all("SESSION_NOT_STARTED", timeout=5) is True
    assert executor.book.trades[0].state == ex.NOT_FILLED and orders.placed("SELL") == []


def test_runner_wires_u4_and_never_touches_another_sessions_record(tmp_path):
    import inspect
    from pathlib import Path
    from unittest.mock import Mock
    from app.engine.runner import Runner
    from app.utils.session_lock import SessionLock
    settings = Settings(storage=StorageConfig(data_dir=str(tmp_path)), live=LiveConfig(paper_mode=False))
    runner = Runner(settings, Mock())
    runner.live.close_all = Mock(return_value=True)
    runner.live.book.trades.append(ex.LiveTrade("P1", "NSE_FO|1", "X", 1, 65, "O1", 150.0, 135.0,
                                                "2026-11-09T10:00:00+05:30", state=ex.OPEN, remaining=65))
    other = SessionLock(runner.session_lock.path)
    assert other.acquire()                                        # another session is running
    try:
        assert runner._other_session_running() is True
        assert runner.abandon_live("SESSION_NOT_STARTED") is False
        runner.live.close_all.assert_not_called()
    finally:
        other.release()
    assert runner.abandon_live("SESSION_NOT_STARTED") is True
    runner.live.close_all.assert_called_once()
    runner.engine.position = SimpleNamespace(position_id="P1", is_open=True)
    assert runner._paper_open("P1") is True and runner._paper_open("P2") is False
    run_src, stop_src = inspect.getsource(Runner.run), inspect.getsource(Runner.shutdown)
    assert run_src.index("self.recover_state()") < run_src.index("self.live.paper_open = self._paper_open")
    assert "abandon_live" in run_src and 'close_all("ENGINE_SHUTDOWN"' in stop_src
    main_src = (Path(inspect.getsourcefile(Runner)).parents[2] / "main.py").read_text(encoding="utf-8")
    assert main_src.index("Mandatory components failed") < main_src.index("runner.abandon_live(")


# ------------------------------------------------- Codex round 1 (8 Nov, U1/U2/U4)

def test_a_partly_filled_stop_is_booked_once_across_exit_retries(tmp_path):
    orders = FakeOrders()
    executor, _, clock = make(tmp_path, orders)
    enter(executor)
    stop = orders.orders[executor.open_trade().stop_order_id]
    stop.update(status="open", filled=65, price=134.0)            # triggered, half filled, working
    orders.held = {"NSE_FO|1": 65}
    real_cancel = orders.cancel
    orders.cancel = lambda order_id: None                         # cancel not taking effect
    close(executor)
    poll_until(executor, clock, 40)                               # many retries meanwhile
    trade = executor.open_trade()
    assert trade is not None and trade.remaining == 65 and trade.sold == 65   # booked once
    assert orders.placed("SELL", "LIMIT") == []                   # never two sellers
    orders.cancel = real_cancel
    poll_until(executor, clock, 40)
    trade = executor.book.trades[0]
    assert trade.state == ex.CLOSED and trade.sold == 130 and orders.held == {}
    assert [c[3] for c in orders.placed("SELL", "LIMIT")] == [65]


def test_broker_flat_never_forgets_a_stop_whose_cancel_is_unconfirmed(tmp_path):
    orders = FakeOrders()
    executor, _, clock = make(tmp_path, orders)
    enter(executor)
    stop_id = executor.open_trade().stop_order_id
    orders.held = {}
    real_cancel = orders.cancel
    orders.cancel = lambda order_id: None                         # cancel refused / not applied
    close(executor)
    poll_until(executor, clock, 60)
    trade = executor.open_trade()
    assert trade is not None and trade.stop_order_id == stop_id   # still managed, not forgotten
    orders.cancel = real_cancel
    poll_until(executor, clock, 40)
    assert executor.book.trades[0].state == ex.CLOSED
    assert orders.orders[stop_id]["status"] == "cancelled" and orders.placed("SELL", "LIMIT") == []


def test_broker_flat_never_puts_a_new_stop_on_a_flat_holding(tmp_path):
    orders = FakeOrders()
    executor, _, clock = make(tmp_path, orders)
    enter(executor)
    stop_id = executor.open_trade().stop_order_id
    orders.orders[stop_id]["status"] = "cancelled"                # owner cancelled it and sold by hand
    orders.held = {}
    close(executor)
    poll_until(executor, clock, 40)
    assert executor.book.trades[0].state == ex.CLOSED
    assert len(orders.placed("SELL", "SL")) == 1 and orders.placed("SELL", "LIMIT") == []


# ------------------------------------------------- Codex round 2 (8 Nov, U1/U2/U4)

def test_partial_fills_are_valued_at_their_own_price_not_the_running_average(tmp_path):
    orders = FakeOrders()
    executor, _, _ = make(tmp_path, orders)
    enter(executor)
    stop = orders.orders[executor.open_trade().stop_order_id]
    stop.update(status="open", filled=65, price=140.0)            # first 65 at 140
    executor.step()
    assert executor.open_trade().sold_value == pytest.approx(65 * 140.0)
    stop.update(status="complete", filled=130, price=145.0)       # next 65 at 150 (average 145)
    executor.step()
    trade = executor.book.trades[0]
    assert trade.state == ex.CLOSED and trade.sold_value == pytest.approx(65 * 140.0 + 65 * 150.0)


def test_fill_price_of_new_units_from_cumulative_broker_averages():
    from app.live.orders import OrderStatus
    price, total = ex.fill_price(OrderStatus("O", "open", 65, 65, 100.0), 65, 0.0)
    assert (price, total) == (100.0, 6_500.0)
    price, total = ex.fill_price(OrderStatus("O", "complete", 130, 0, 110.0), 65, total)
    assert price == pytest.approx(120.0) and total == pytest.approx(14_300.0)


def test_forced_close_holds_the_session_lock_throughout(tmp_path):
    from unittest.mock import Mock
    from app.engine.runner import Runner
    from app.utils.session_lock import SessionLock
    settings = Settings(storage=StorageConfig(data_dir=str(tmp_path)), live=LiveConfig(paper_mode=False))
    runner = Runner(settings, Mock())
    runner.live.book.trades.append(ex.LiveTrade("P1", "NSE_FO|1", "X", 1, 65, "O1", 150.0, 135.0,
                                                "2026-11-09T10:00:00+05:30", state=ex.OPEN, remaining=65))
    seen = []

    def close_all(reason, timeout):
        rival = SessionLock(runner.session_lock.path)
        seen.append(rival.acquire())                              # another session trying to start
        rival.release()
        return True
    runner.live.close_all = close_all
    assert runner.abandon_live("SESSION_NOT_STARTED") is True
    assert seen == [False]
    probe = SessionLock(runner.session_lock.path)
    assert probe.acquire()                                        # released afterwards
    probe.release()


# ------------------------------------------------- Codex round 3 (8 Nov, U1/U2/U4)

def test_an_uncertain_replacement_stop_is_resolved_before_any_sell(tmp_path):
    orders = FakeOrders()
    executor, _, clock = make(tmp_path, orders)
    enter(executor)
    real_place, real_book = orders.place, orders.order_book
    state = {"sells_refused": 2, "stop_lost": True, "book_down": False}

    def book():
        if state["book_down"]:
            raise OrderUncertain("book timed out")
        return real_book()

    def place(**order):
        if order["side"] == "SELL" and order["order_type"] != "SL" and state["sells_refused"] > 0:
            state["sells_refused"] -= 1
            raise OrderError("HTTP 400 price band")
        if order["order_type"] == "SL" and len(orders.placed("SELL", "SL")) == 1 and state["stop_lost"]:
            state["stop_lost"], state["book_down"] = False, True
            orders.fail_place, orders.record_anyway = OrderUncertain("timed out"), True
        return real_place(**order)
    orders.place, orders.order_book = place, book
    close(executor)                                               # sells refused; re-protect is uncertain
    trade = executor.open_trade()
    assert trade.stop_unknown_tag and not trade.stop_order_id     # remembered, not forgotten
    state["book_down"] = False
    for _ in range(30):
        clock.advance(2)
        executor.step()
        assert len(working(orders)) <= 1                          # never a sell beside a stop
    trade = executor.book.trades[0]
    assert trade.state == ex.CLOSED and orders.held == {}         # sold exactly once, never short


def test_a_stop_proven_absent_is_placed_again(tmp_path):
    orders = FakeOrders()
    executor, _, clock = make(tmp_path, orders)
    orders.buy_fills = True
    real_place = orders.place
    lost = [True]

    def place(**order):
        if order["order_type"] == "SL" and lost[0]:
            lost[0] = False
            orders.fail_place = OrderUncertain("timed out")         # never reached the exchange
        return real_place(**order)
    orders.place = place
    enter(executor)
    assert executor.open_trade().stop_unknown_tag
    poll_until(executor, clock, 10)
    trade = executor.open_trade()
    assert trade.stop_order_id and not trade.stop_unknown_tag
    assert len(working(orders)) == 1


def test_exit_backoff_stays_bounded_after_very_many_retries(tmp_path):
    orders = FakeOrders()
    executor, _, _ = make(tmp_path, orders)
    enter(executor)
    trade = executor.open_trade()
    trade.exit_pending, trade.exit_attempts = True, 5000      # Codex round 4: 2.0 ** 1024 overflowed
    executor._exit_failed(trade, "still refused")
    assert trade.exit_attempts == 5001 and trade.exit_retry_at


# ------------------------------------------------- Codex round 6 (8 Nov, U1/U2/U4)

def test_every_exit_sell_gets_a_tag_never_used_before(tmp_path):
    orders = FakeOrders()
    executor, _, clock = make(tmp_path, orders, max_lots=2)
    enter(executor)
    close(executor, exit_premium=170.0, fraction=0.5)             # a successful partial exit
    orders.sell_fills = False
    real_cancel = orders.cancel

    def cancel_ignores_sells(order_id):
        if orders.orders[order_id]["type"] == "SL":
            real_cancel(order_id)
    orders.cancel = cancel_ignores_sells
    close(executor, exit_premium=160.0)                           # final exit gets stuck
    stuck = executor.open_trade().exit_order_id
    orders.orders[stuck].update(status="cancelled")               # ends unfilled
    orders.sell_fills, orders.cancel = True, real_cancel
    orders.fail_place, orders.record_anyway = OrderUncertain("timed out"), True
    poll_until(executor, clock, 40)                               # replacement's answer lost
    tags = [o["tag"] for o in orders.orders.values() if o["side"] == "SELL" and o["type"] != "SL"]
    assert len(tags) == len(set(tags))                            # never reused
    trade = executor.book.trades[0]
    assert trade.state == ex.CLOSED and orders.held == {} and trade.sold == 130


def test_session_lock_is_taken_before_live_reconciliation_and_reused_by_run():
    import inspect
    from app.engine.runner import Runner
    validate, acquire = inspect.getsource(Runner.validate), inspect.getsource(Runner.acquire_lock)
    assert validate.index("self._take_session_lock()") < validate.index("self.live.start()")
    assert "self.session_lock.handle is None and not self.session_lock.acquire()" in acquire


# ------------------------------------------------- Codex round 8 (8 Nov, U1/U2/U4)

def test_forced_close_exits_a_buy_that_fills_after_the_cancel_was_unconfirmed(tmp_path):
    orders = FakeOrders()
    orders.buy_fills = False
    executor, _, clock = make(tmp_path, orders)
    executor.sleep = clock.advance
    enter(executor)
    buy = executor.open_trade().entry_order_id
    real_cancel, calls = orders.cancel, [0]

    def cancel(order_id):
        calls[0] += 1
        if order_id == buy and calls[0] == 1:
            return                                                # first cancel not applied
        if order_id == buy and orders.orders[buy]["status"] == "open":
            orders.orders[buy].update(status="complete", filled=130)   # it filled meanwhile
            orders._hold("NSE_FO|1", "BUY", 130)
            return
        real_cancel(order_id)
    orders.cancel = cancel
    assert executor.close_all("SESSION_NOT_STARTED", timeout=30) is True
    trade = executor.book.trades[0]
    assert trade.state == ex.CLOSED and orders.held == {}


def test_lock_file_errors_fail_validation_cleanly_not_with_an_exception(tmp_path, monkeypatch):
    from unittest.mock import Mock
    from app.engine.runner import Runner
    settings = Settings(storage=StorageConfig(data_dir=str(tmp_path)), live=LiveConfig(paper_mode=False))
    runner = Runner(settings, Mock())

    def broken(*args, **kwargs):
        raise OSError("drive unavailable")
    monkeypatch.setattr(runner.session_lock, "acquire", broken)
    assert runner._take_session_lock() is False
    runner.live.book.trades.append(ex.LiveTrade("P1", "NSE_FO|1", "X", 1, 65, "O1", 150.0, 135.0,
                                                "2026-11-09T10:00:00+05:30", state=ex.OPEN, remaining=65))
    from app.utils import session_lock
    monkeypatch.setattr(session_lock.SessionLock, "acquire", broken)
    assert runner.abandon_live("SESSION_NOT_STARTED") is False   # reported, never raised


# ------------------------------------------------- Codex round 9 (8 Nov, U1/U2/U4)

def test_a_failing_partial_exit_is_widened_when_the_paper_position_is_gone(tmp_path):
    orders = FakeOrders()
    executor, _, clock = make(tmp_path, orders, max_lots=2)
    enter(executor)
    real_place, refusing = orders.place, [True]

    def place(**order):
        if order["side"] == "SELL" and order["order_type"] != "SL" and refusing[0]:
            raise OrderError("HTTP 400")
        return real_place(**order)
    orders.place = place
    close(executor, exit_premium=170.0, fraction=0.5)             # partial exit keeps failing
    assert executor.open_trade().exit_keep == 65
    executor.paper_open = lambda pid: False                       # and the final paper exit is lost
    poll_until(executor, clock, 20)
    assert executor.open_trade().exit_keep == 0                   # widened to everything
    refusing[0] = False
    poll_until(executor, clock, 40)
    assert executor.book.trades[0].state == ex.CLOSED and orders.held == {}


def test_day_roll_rewires_orphan_detection():
    import inspect
    from app.engine.runner import Runner
    roll = inspect.getsource(Runner._roll_day_if_needed)
    assert roll.index("live_executor.build(") < roll.index("self.live.paper_open = self._paper_open")


# ------------------------------------------------------------ 9 Nov skip reasons

def test_a_skipped_entry_says_which_limit_stopped_it_without_the_balance(tmp_path):
    orders = FakeOrders(funds=5_000.0)
    executor, mail, _ = make(tmp_path, orders)
    enter(executor)
    rows = (tmp_path / DAY.isoformat() / "live_orders.jsonl").read_text(encoding="utf-8")
    assert "available funds below one lot (needs about Rs" in rows and "5,000" not in rows
    budget_hit, _, _ = make(tmp_path / "b", FakeOrders(), day_loss_limit=100)
    enter(budget_hit)
    rows = (tmp_path / "b" / DAY.isoformat() / "live_orders.jsonl").read_text(encoding="utf-8")
    assert "more than the remaining day-loss budget Rs 100" in rows
    assert "available funds" not in rows


# ---------------------------------------------------------------- 11 Nov 2026: funds reply failures

class _FundsFails(FakeOrders):
    def __init__(self, error):
        super().__init__()
        self.error = error

    def available_funds(self):
        raise self.error


@pytest.mark.parametrize("error", [ex.OrderUncertain("GET get-funds-and-margin timed out"),
                                   ex.OrderError("funds reply has no usable available_margin")])
def test_an_unreadable_funds_reply_skips_the_entry_as_funds_unknown(tmp_path, error):
    executor, _, _ = make(tmp_path, orders=_FundsFails(error))
    enter(executor)
    events = [json.loads(line) for line in
              (tmp_path / DAY.isoformat() / "live_orders.jsonl").read_text(encoding="utf-8").splitlines()]
    skipped = [e for e in events if e.get("event") == "ENTRY_SKIPPED"]
    assert executor.orders.placed() == []
    assert skipped and skipped[-1]["reasons"][0].startswith("funds unknown")


class _Response:
    def __init__(self, payload):
        self.status_code, self.payload = 200, payload

    def json(self):
        return self.payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _Session:
    def __init__(self, payload):
        self.payload, self.proxies = payload, {}

    def request(self, *args, **kwargs):
        return _Response(self.payload)


@pytest.mark.parametrize("data", [{"equity": {}}, {"equity": {"available_margin": None}},
                                  {"equity": {"available_margin": "n/a"}}, {}, {"equity": {"available_margin": "nan"}}])
def test_a_funds_reply_without_a_usable_figure_is_an_error_not_zero(data):
    from app.live.orders import OrderError, UpstoxOrderClient
    client = UpstoxOrderClient(Settings(), session=_Session({"status": "success", "data": data}))
    client._headers = lambda: {}
    with pytest.raises(OrderError, match="no usable available_margin"):
        client.available_funds()


def test_a_funds_reply_with_a_figure_is_read_exactly():
    from app.live.orders import UpstoxOrderClient
    client = UpstoxOrderClient(Settings(), session=_Session({"status": "success",
                                                             "data": {"equity": {"available_margin": 13319.5}}}))
    client._headers = lambda: {}
    assert client.available_funds() == 13319.5
