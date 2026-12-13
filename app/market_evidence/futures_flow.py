"""Futures participation and approximate order flow from the F3 recorder's tick file.

Reuses the existing pipeline: app/market_data/orderflow_recorder.py writes one JSON
frame per feed snapshot (about one per second) to C:\\NiftyData\\ticks\\<day>\\<key>.jsonl.
`FuturesTape` tails that file incrementally (byte offset, partial last line kept)
and never fetches anything itself. Frames received after the cycle timestamp are
held back for the next cycle, so no live value can see the future.

Per 5-minute bar the definitions match research/orderflow_bars.py exactly:
  volume     sum of positive vtt increments (a reset is rejected, never counted)
  delta      ESTIMATED aggressor delta: an increment is signed by where ltp sits
             against the PREVIOUS frame's best bid/ask (>= ask buy, <= bid sell),
             else by the tick rule. Several trades can hide inside one increment,
             so the aggressor split is APPROXIMATE and labelled so in every record.
  obi        (sum bid qty - sum ask qty) / total over the top `depth_levels` levels

RVOL compares the bar's volume with the median for the SAME clock bucket over prior
sessions only, rebuilt from their tick files with exactly the live bar rules
(bar_problem) and cached per day. Today's file is never part of its own baseline.
"""

import json
import statistics
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.market_evidence.models import (
    finite, missing, ok, ratio, stale, unsupported,
)

AGGRESSOR_METHOD = "APPROXIMATE_FRAME_QUOTE_RULE"
SESSION = ("09:15", "15:30")


def _best(depth):
    try:
        bid, ask = depth[0][1], depth[0][3]
        return (bid, ask) if finite(bid) and finite(ask) and ask > bid > 0 else (None, None)
    except (TypeError, IndexError):
        return None, None


def _obi(depth, levels):
    try:
        rows = [x for x in (depth or [])[:levels] if x]
        bq = sum(x[0] for x in rows if finite(x[0]))
        aq = sum(x[2] for x in rows if finite(x[2]))
    except (TypeError, IndexError):
        return None
    total = bq + aq
    return (bq - aq) / total if total > 0 else None


def bar_start(moment: datetime) -> datetime:
    return moment.replace(minute=moment.minute - moment.minute % 5, second=0, microsecond=0)


class FuturesTape:
    """Incremental per-bar aggregates for one session and one futures instrument."""

    def __init__(self, path: Path, depth_levels: int = 5, keep_bars: int = 90, max_gap_seconds: float = 20):
        self.path = Path(path)
        self.depth_levels = depth_levels
        self.max_gap_seconds = max_gap_seconds
        self.keep_bars = keep_bars
        self.offset = 0
        self.remainder = b""
        self.pending: list[dict] = []        # parsed frames received after the last cutoff
        self.prev = None
        self.last_sign = 0
        self.bars: dict[datetime, dict] = {}
        self.last_frame_at: datetime | None = None
        self.torn_lines = 0
        self.out_of_order = 0
        self.read_errors = 0

    def _read_new(self):
        try:
            with open(self.path, "rb") as handle:
                handle.seek(self.offset)
                chunk = handle.read()
        except FileNotFoundError:
            return
        except OSError:
            self.read_errors += 1
            return
        self.offset += len(chunk)
        data = self.remainder + chunk
        lines = data.split(b"\n")
        self.remainder = lines.pop()                 # an unterminated last line waits
        for line in lines:
            if not line.strip():
                continue
            try:
                frame = json.loads(line)
                frame["t"] = datetime.fromisoformat(frame["recv"])
                self.pending.append(frame)
            except (ValueError, KeyError, TypeError):
                self.torn_lines += 1

    def advance(self, cutoff: datetime) -> None:
        """Consume every frame received at or before `cutoff`."""
        self._read_new()
        keep, ready = [], []
        for frame in self.pending:
            (ready if frame["t"] <= cutoff else keep).append(frame)
        self.pending = keep
        ready.sort(key=lambda f: f["t"])
        for frame in ready:
            self._consume(frame)

    def _consume(self, r):
        if self.last_frame_at is not None and r["t"] < self.last_frame_at:
            self.out_of_order += 1
            return
        self.last_frame_at = r["t"]
        clock = r["t"].strftime("%H:%M")
        prev = self.prev
        self.prev = r
        if not SESSION[0] <= clock < SESSION[1]:
            return
        start = bar_start(r["t"])
        bar = self.bars.get(start)
        if bar is None:
            bar = self.bars[start] = {"frames": 0, "vol": 0.0, "buy": 0.0, "sell": 0.0, "open": None,
                                      "high": None, "low": None, "close": None, "oi_first": None,
                                      "oi_last": None, "obi": [], "max_gap_s": 0.0,
                                      "bid_refill": 0.0, "ask_refill": 0.0, "last_t": None, "first_t": r["t"]}
            for old in sorted(self.bars)[:-self.keep_bars]:
                del self.bars[old]
        bar["frames"] += 1
        if bar["last_t"] is not None:
            bar["max_gap_s"] = max(bar["max_gap_s"], (r["t"] - bar["last_t"]).total_seconds())
        bar["last_t"] = r["t"]
        ltp = r.get("ltp")
        if finite(ltp) and ltp > 0:
            bar["open"] = bar["open"] if bar["open"] is not None else ltp
            bar["high"] = ltp if bar["high"] is None else max(bar["high"], ltp)
            bar["low"] = ltp if bar["low"] is None else min(bar["low"], ltp)
            bar["close"] = ltp
        if finite(r.get("oi")):
            bar["oi_first"] = bar["oi_first"] if bar["oi_first"] is not None else r["oi"]
            bar["oi_last"] = r["oi"]
        obi = _obi(r.get("depth"), self.depth_levels)
        if obi is not None:
            bar["obi"].append((r["t"], obi))
        if prev is None:
            return
        # An increment spanning a feed outage holds volume traded at unknown times
        # (possibly in earlier bars): it is not attributed, and the bar is tainted.
        # The pre-open -> 09:15 step is the opening auction, not an outage; the RVOL
        # baseline (research/orderflow_bars.py) counts it in the 09:15 bar too.
        in_session_gap = prev["t"].strftime("%H:%M") >= SESSION[0]
        if in_session_gap and (r["t"] - prev["t"]).total_seconds() > self.max_gap_seconds:
            bar["outage_increment"] = True
            return
        # Volume and estimated aggressor side (same rule as research/orderflow_bars.py).
        # A pair without cumulative volume is counted: the bar's volume is then unknown,
        # never an AVAILABLE zero.
        if not (finite(r.get("vtt")) and finite(prev.get("vtt"))):
            bar["vtt_missing"] = bar.get("vtt_missing", 0) + 1
        else:
            inc = r["vtt"] - prev["vtt"]
            if inc < 0:
                bar["vtt_reset"] = True                 # provider reset: this bar's volume is unknown
            if inc > 0:
                bid, ask = _best(prev.get("depth"))
                pltp = prev.get("ltp")
                if bid is not None and finite(ltp) and ltp >= ask:
                    sign = 1
                elif bid is not None and finite(ltp) and ltp <= bid:
                    sign = -1
                elif finite(ltp) and finite(pltp) and ltp != pltp:
                    sign = 1 if ltp > pltp else -1
                else:
                    sign = self.last_sign
                self.last_sign = sign or self.last_sign
                bar["vol"] += inc
                if sign > 0:
                    bar["buy"] += inc
                elif sign < 0:
                    bar["sell"] += inc
        # Replenishment: size added back at an UNCHANGED best price (approximate)
        pb, pa = _best(prev.get("depth"))
        cb, ca = _best(r.get("depth"))
        try:
            if pb is not None and cb == pb:
                gain = r["depth"][0][0] - prev["depth"][0][0]
                bar["bid_refill"] += max(0.0, gain)
            if pa is not None and ca == pa:
                gain = r["depth"][0][2] - prev["depth"][0][2]
                bar["ask_refill"] += max(0.0, gain)
        except (TypeError, IndexError, KeyError):
            pass

    def bar(self, start: datetime):
        return self.bars.get(start)


def coverage_gap(bar, start) -> float:
    """Longest stretch of the 5-minute bar with no frame, INCLUDING its two edges, so a
    feed that stopped mid-bar (and resumed later) is never taken for a complete bar."""
    if bar is None or bar.get("last_t") is None:
        return float("inf")
    end = start + timedelta(minutes=5)
    lead = (bar["first_t"] - start).total_seconds()
    trail = (end - bar["last_t"]).total_seconds()
    return max(bar["max_gap_s"], lead, trail)


def bar_problem(bar, start, cfg):
    """Why a bar's futures/volume evidence is unusable, or None. ONE rule for live bars
    and for the RVOL baseline, so the two can never be judged differently."""
    if bar is None:
        return "no frames in this bar"
    if bar["frames"] < cfg.futures_min_frames:
        return f"only {bar['frames']} frames (feed gap)"
    if bar["close"] is None:
        return "no traded price in this bar"
    if bar.get("outage_increment"):
        return "volume increment spans a feed outage"
    if bar.get("vtt_missing"):
        return f"cumulative volume missing on {bar['vtt_missing']} frame pairs"
    if bar.get("vtt_reset"):
        return "cumulative volume reset inside the bar"
    gap = coverage_gap(bar, start)
    if gap > cfg.futures_max_gap_seconds:
        return f"incomplete bar: {gap:.0f}s without frames (edges included)"
    return None


def complete_bar_volumes(path: Path, cfg) -> dict[str, float]:
    """{HH:MM: volume} for the bars of one recorded session that pass bar_problem."""
    tape = FuturesTape(path, cfg.depth_levels, keep_bars=200, max_gap_seconds=cfg.futures_max_gap_seconds)
    tape.advance(datetime(2100, 1, 1, tzinfo=timezone.utc))
    return {start.strftime("%H:%M"): bar["vol"] for start, bar in tape.bars.items()
            if bar_problem(bar, start, cfg) is None and bar["vol"] > 0}


def recorded_file(tick_root: Path, day: str):
    """The front-month file the F3 recorder wrote that day (largest wins if it rolled)."""
    files = sorted((Path(tick_root) / day).glob("NSE_FO_*.jsonl"), key=lambda p: p.stat().st_size, reverse=True)
    return files[0] if files else None


def rvol_baseline(tick_root: Path, cache_dir: Path, today: str, cfg) -> dict[str, list[float]]:
    """{HH:MM: [volumes]} from prior sessions' tick files only (never today), each bar
    judged by the same bar_problem rule as live bars. Each day is computed once and
    cached under cache_dir (keyed by the threshold fingerprint)."""
    out: dict[str, list[float]] = {}
    root = Path(tick_root)
    if not root.exists():
        return out
    days = sorted(p.name for p in root.glob("????-??-??") if p.is_dir() and p.name < today)
    days = [d for d in days if recorded_file(root, d) is not None][-cfg.rvol_lookback_sessions:]
    for day in days:
        cache = Path(cache_dir) / f"{day}.json"
        volumes = None
        try:
            data = json.loads(cache.read_text(encoding="utf-8"))
            if data.get("fingerprint") == cfg.fingerprint():
                volumes = data["volumes"]
        except (OSError, ValueError, KeyError, AttributeError):
            pass
        if volumes is None:
            volumes = complete_bar_volumes(recorded_file(root, day), cfg)
            try:
                from app.utils.durable_artifacts import atomic_json
                atomic_json(cache, {"fingerprint": cfg.fingerprint(), "volumes": volumes})
            except (OSError, ValueError):
                pass                                        # a cache miss next time, nothing worse
        for clock, vol in volumes.items():
            out.setdefault(clock, []).append(vol)
    return out


def compute(tape, inp, spot_bars, atr, baseline, cfg) -> dict:
    """Futures participation + order-flow groups for the completed bar at inp.candle_start."""
    fut, flow = {}, {}
    names_f = ("futures_close", "futures_return_5m", "futures_return_15m", "futures_volume_5m",
               "futures_rvol", "futures_volume_percentile", "futures_price_direction",
               "spot_futures_direction_agreement", "futures_oi_change")
    names_o = ("aggressive_buy_volume", "aggressive_sell_volume", "delta_volume", "imbalance",
               "obi", "obi_mean_30s", "obi_mean_60s", "obi_sign_persistence", "bid_replenishment",
               "ask_replenishment", "price_efficiency", "absorption_state")
    if tape is None:
        reason = "no futures recorder this session (ORDERFLOW_OFF or no front-month future)"
        return {"futures": {n: missing(reason) for n in names_f},
                "order_flow": {n: missing(reason) for n in names_o}, "quality": "MISSING"}
    tape.advance(inp.cycle_timestamp)
    if tape.last_frame_at is None or (inp.cycle_timestamp - tape.last_frame_at).total_seconds() > cfg.futures_stale_seconds:
        why = "no futures frame yet" if tape.last_frame_at is None else f"last frame {tape.last_frame_at:%H:%M:%S}"
        return {"futures": {n: stale(why) for n in names_f},
                "order_flow": {n: stale(why) for n in names_o}, "quality": "STALE"}
    start = inp.candle_start
    bar = tape.bar(start)
    gap = coverage_gap(bar, start)
    why = bar_problem(bar, start, cfg)
    if why:
        return {"futures": {n: missing(why) for n in names_f},
                "order_flow": {n: missing(why) for n in names_o}, "quality": "MISSING"}
    # Earlier bars feed returns only when they too were fully covered.
    complete = lambda b, s: (b is not None and b.get("close") is not None
                             and coverage_gap(b, s) <= cfg.futures_max_gap_seconds)
    prev = tape.bar(start - timedelta(minutes=5))
    prev = prev if complete(prev, start - timedelta(minutes=5)) else None
    prev3 = tape.bar(start - timedelta(minutes=15))
    prev3 = prev3 if complete(prev3, start - timedelta(minutes=15)) else None
    fut["futures_close"] = ok(bar["close"], "futures ticks")
    r5 = (bar["close"] - prev["close"]) if prev and prev.get("close") else None
    r15 = (bar["close"] - prev3["close"]) if prev3 and prev3.get("close") else None
    fut["futures_return_5m"] = ok(r5) if r5 is not None else missing("previous bar unavailable")
    fut["futures_return_15m"] = ok(r15) if r15 is not None else missing("bar 15 minutes ago unavailable")
    fut["futures_volume_5m"] = ok(bar["vol"])
    sample = baseline.get(start.strftime("%H:%M"), [])
    sessions = len(sample)
    if sessions >= cfg.rvol_min_sessions:
        median = statistics.median(sample)
        fut["futures_rvol"] = ok(ratio(bar["vol"], median), f"median of {sessions} prior sessions")
        fut["futures_volume_percentile"] = ok(100.0 * sum(v < bar["vol"] for v in sample) / sessions)
    else:
        fut["futures_rvol"] = missing(f"{sessions} prior sessions at this clock (< {cfg.rvol_min_sessions})")
        fut["futures_volume_percentile"] = missing("baseline too short")
    move = bar["close"] - bar["open"]
    direction = "FLAT" if abs(move) < cfg.futures_flat_points else ("UP" if move > 0 else "DOWN")
    fut["futures_price_direction"] = ok(direction)
    spot_now = spot_bars[-1] if spot_bars else None
    if spot_now is not None and spot_now.start == start and r5 is not None and len(spot_bars) > 1:
        spot_move = spot_now.close - spot_bars[-2].close
        if spot_move == 0 or r5 == 0:
            fut["spot_futures_direction_agreement"] = missing("one side unchanged")
        else:
            fut["spot_futures_direction_agreement"] = ok((spot_move > 0) == (r5 > 0))
    else:
        fut["spot_futures_direction_agreement"] = missing("spot or futures bar unavailable")
    if bar["oi_first"] is not None and bar["oi_last"] is not None:
        fut["futures_oi_change"] = ok(bar["oi_last"] - bar["oi_first"], "raw change, not interpreted")
    else:
        fut["futures_oi_change"] = missing("no OI in frames")

    # Order flow (approximate aggressor side)
    src = AGGRESSOR_METHOD
    flow["aggressive_buy_volume"] = ok(bar["buy"], src)
    flow["aggressive_sell_volume"] = ok(bar["sell"], src)
    delta = bar["buy"] - bar["sell"]
    flow["delta_volume"] = ok(delta, src)
    imbalance = ratio(delta, bar["vol"])
    flow["imbalance"] = ok(imbalance, src) if imbalance is not None else missing("no traded volume")
    end = start + timedelta(minutes=5)
    obis = bar["obi"]
    flow["obi"] = ok(statistics.fmean(v for _, v in obis)) if obis else missing("no depth in frames")
    for secs in (30, 60):
        window = [v for t, v in obis if t >= min(end, inp.cycle_timestamp) - timedelta(seconds=secs)]
        flow[f"obi_mean_{secs}s"] = ok(statistics.fmean(window)) if window else missing("no depth in window")
    if obis and flow["obi"].ok and flow["obi"].value != 0:
        sign = 1 if flow["obi"].value > 0 else -1
        flow["obi_sign_persistence"] = ok(sum(1 for _, v in obis if v * sign > 0) / len(obis))
    else:
        flow["obi_sign_persistence"] = missing("no depth or zero mean imbalance")
    for side, refill, hit in (("bid", bar["bid_refill"], bar["sell"]), ("ask", bar["ask_refill"], bar["buy"])):
        if hit >= cfg.replenish_min_volume:
            flow[f"{side}_replenishment"] = ok(refill / hit, "size re-added at unchanged best / aggressor volume (approx.)")
        else:
            flow[f"{side}_replenishment"] = missing("too little aggressor volume on that side")
    move_atr = ratio(move, atr)
    if imbalance is None or move_atr is None:
        flow["price_efficiency"] = missing("ATR or volume unavailable")
        flow["absorption_state"] = ok("UNKNOWN")
    elif abs(imbalance) < cfg.imbalance_min:
        flow["price_efficiency"] = missing(f"|imbalance| < {cfg.imbalance_min}: efficiency undefined")
        flow["absorption_state"] = ok("BALANCED")
    else:
        # Move in ATR per unit of signed imbalance; the floor above keeps it finite.
        flow["price_efficiency"] = ok(move_atr / imbalance)
        buying = imbalance > 0
        effective = (move_atr if buying else -move_atr) >= cfg.effective_move_atr
        flow["absorption_state"] = ok(("BUY_PRESSURE_" if buying else "SELL_PRESSURE_")
                                      + ("EFFECTIVE" if effective else "ABSORBED"))
    flow["absorption_confidence"] = ok("LOW", "unvalidated exploratory classification")
    flow["aggressor_method"] = ok(src)
    flow["components"] = ok({"futures_move_points": move, "atr": atr, "volume": bar["vol"],
                             "frames": bar["frames"], "max_gap_s": gap})
    flow["true_trade_by_trade_delta"] = unsupported("feed delivers snapshots, not every trade")
    quality = "AVAILABLE" if gap <= 10 else "GAPPY"
    return {"futures": fut, "order_flow": flow, "quality": quality}


def tick_path(root: Path, day: str, instrument_key: str) -> Path:
    return Path(root) / day / (instrument_key.replace("|", "_") + ".jsonl")
