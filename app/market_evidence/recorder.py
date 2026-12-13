"""Shadow recorder: one write-once evidence record per completed engine cycle.

Threading: `capture()` runs on the engine thread AFTER the cycle's decision is final
and only copies values into a frozen MarketEvidenceInput. `submit()` is a
non-blocking put on a small bounded queue; a full queue drops the snapshot and
counts it. All computation, file reads and writes happen on this module's own
daemon thread, never on the engine or risk-monitor threads and never on the shared
live-safety lanes, so a slow disk here cannot latch an engine fault.

Records: <data>/<day>/market_evidence.jsonl, append-only, one JSON line per cycle,
flushed and fsynced. A cycle already in the file (restart) or older than the last
recorded cycle is skipped and counted, never rewritten. No secrets are read or
written: inputs are market data and engine decisions only.
"""

import json
import os
import queue
import threading
from collections import deque
from datetime import date, datetime
from pathlib import Path

from app.market_evidence import EVIDENCE_VERSION
from app.market_evidence import config as evidence_config
from app.market_evidence import futures_flow, gate, levels, options_context, scorer, structure, volatility
from app.market_evidence.models import Bar, MarketEvidenceInput, group, price
from app.utils.logging import get_logger

LOGGER = get_logger("market_evidence")
FILE_NAME = "market_evidence.jsonl"
QUEUE_MAX = 4
TICK_ROOT = Path(r"C:\NiftyData\ticks")
CHECKPOINTS = Path(r"C:\NiftyData\source_checkpoints")
# NSE closing-session change: from this session the index has no real bars after 15:10.
# A session-format date, not an expiry (expiries are always discovered from the chain).
CLOSING_AUCTION_SINCE = date(2026, 8, 3)
REGULAR_SESSION = ("09:15", "15:30")        # bar starts kept; pre-open bars are dropped


def engine_version() -> str:
    """Release recorded by the newest deploy checkpoint, else 'unknown'."""
    try:
        records = sorted(CHECKPOINTS.glob("*/deployed.json"), key=lambda p: p.stat().st_mtime)
        if records:
            data = json.loads(records[-1].read_text(encoding="utf-8"))
            return str(data.get("release") or data.get("version") or "unknown")
    except (OSError, ValueError, AttributeError):
        pass
    return "unknown"


def capture(inputs, result, settings, futures_key=None, version="") -> MarketEvidenceInput:
    """Engine thread: copy one finished cycle into an immutable input. Cheap and pure."""
    snapshot = result.snapshot
    # snapshot.candles_5m keeps only 60 bars; EMA50 and RV-medium need more, so copy the
    # engine's full closed list, cut at this cycle's bar (never a later one).
    full = tuple(Bar(c.start, c.open, c.high, c.low, c.close)
                 for c in inputs.closed_candles if getattr(c, "closed", False)
                 and c.start <= snapshot.candle_start)
    signal = result.signal
    position = result.position
    return MarketEvidenceInput(
        session_date=snapshot.timestamp.date().isoformat(),
        cycle_timestamp=snapshot.timestamp, candle_start=snapshot.candle_start,
        spot=snapshot.spot, bars=full[-400:],
        chain=snapshot.option_chain, chain_stale_seconds=settings.feed.option_chain_stale_seconds,
        option_metrics=snapshot.option_metrics,
        vix=snapshot.volatility.vix, vix_percentile=snapshot.volatility.vix_percentile,
        vix_history_days=snapshot.volatility.vix_history_days, futures_key=futures_key,
        existing_candidate=str(signal.candidate) if signal is not None else "NO_TRADE",
        existing_filtered_candidate=(str(signal.filtered_candidate)
                                     if signal is not None and getattr(signal, "filtered_candidate", None) else None),
        existing_score_bull=getattr(signal, "bullish_score", None),
        existing_score_bear=getattr(signal, "bearish_score", None),
        existing_decision=str(result.decision),
        existing_entry_taken=bool(position is not None and str(result.decision) in ("BUY_CALL_ALERT", "BUY_PUT_ALERT")),
        paper_trade_id=position.position_id if position is not None else None,
        engine_version=version, health_may_signal=bool(snapshot.health.may_signal),
    )


class SessionState:
    """Per-session rolling memory; rebuilt from files after a restart."""

    def __init__(self, day, day_folder, data_root, cfg, research_root, tick_root=TICK_ROOT):
        self.day = day
        self.day_folder = Path(day_folder)
        self.cfg = cfg
        self.vix_history = deque(maxlen=200)
        self.last_iv = None
        self.previous_chain = None
        self.tape = None
        self.tape_key = None
        prior = sorted(p for p in Path(data_root).glob("????-??-??") if p.is_dir() and p.name < day)
        self.prior_folders = prior
        self.rvol = futures_flow.rvol_baseline(tick_root, Path(research_root) / "market_evidence" / "futures_bars",
                                               day, cfg)
        self._option_baselines = {}
        self.recorded = set()
        self.last_cycle = None
        path = self.day_folder / FILE_NAME
        if path.exists():
            with open(path, encoding="utf-8") as handle:
                for line in handle:
                    try:
                        record = json.loads(line)
                        self.recorded.add(record["cycle_timestamp"])
                        stamp = datetime.fromisoformat(record["cycle_timestamp"])
                        self.last_cycle = stamp if self.last_cycle is None else max(self.last_cycle, stamp)
                    except (ValueError, KeyError, TypeError):
                        continue                    # a torn last line is skipped, never repaired

    def option_baseline(self, clock):
        if clock not in self._option_baselines:
            self._option_baselines[clock] = options_context.volume_baseline(
                self.prior_folders, clock, self.cfg.option_volume_lookback_sessions)
        return self._option_baselines[clock]

    def tape_for(self, key, tick_root):
        if key is None:
            return None
        if self.tape is None or self.tape_key != key:
            self.tape = futures_flow.FuturesTape(futures_flow.tick_path(tick_root, self.day, key),
                                                 self.cfg.depth_levels,
                                                 max_gap_seconds=self.cfg.futures_max_gap_seconds)
            self.tape_key = key
        return self.tape


def evaluate(inp: MarketEvidenceInput, state: SessionState, cfg, tick_root=TICK_ROOT) -> dict:
    """Pure evidence computation for one cycle (plus the session's rolling state)."""
    bars = [b for b in inp.bars if b.valid]
    dropped = len(inp.bars) - len(bars)
    # Regular-session bars only (09:15-15:30): the engine also stores pre-open bars
    # (09:05, 09:10), whose indicative prints must not enter the opening range,
    # previous-day levels, ATR, EMA or FVGs.
    session = [b for b in bars if REGULAR_SESSION[0] <= b.start.strftime("%H:%M") < REGULAR_SESSION[1]]
    pre_open = len(bars) - len(session)
    ordered = sorted(session, key=lambda b: b.start)
    unique = []
    for bar in ordered:
        if unique and unique[-1].start == bar.start:
            unique[-1] = bar                           # duplicate stamp: keep the later copy
        else:
            unique.append(bar)
    today = inp.cycle_timestamp.date()
    struct = structure.compute(unique, today, cfg)
    level_result = levels.compute(struct, unique, today, cfg)
    usable, _ = options_context.chain_usable(inp)
    atm = options_context.atm_strike(inp.chain, inp.spot) if usable else None
    vol = volatility.compute(inp, struct, state, usable, atm, cfg)
    opts = options_context.compute(inp, state.previous_chain, state.option_baseline(inp.candle_start.strftime("%H:%M")), cfg)
    if usable:
        state.previous_chain = inp.chain
    tape = state.tape_for(inp.futures_key, tick_root)
    flow = futures_flow.compute(tape, inp, struct["today"], struct["atr"], state.rvol, cfg)

    groups = {"structure": struct["features"],
              "levels": dict(level_result["features"], sweep_state=level_result["sweep"],
                             fvg_state=level_result["fvg"], ifvg_state=level_result["ifvg"]),
              "futures": flow["futures"], "order_flow": flow["order_flow"],
              "volatility": vol, "options": opts}
    summary = scorer.summarise(groups, inp.existing_candidate, cfg)
    # From 2026-08-03 the index has no real bars after the 15:10 bar (closing auction);
    # evidence for those cycles is flagged so the evaluation can exclude it.
    closing = (inp.candle_start.strftime("%H:%M") > "15:10"
               and inp.candle_start.date() >= CLOSING_AUCTION_SINCE)
    quality = {"closing_session_bar": closing,
               "dropped_invalid_bars": dropped, "outside_session_bars": pre_open,
               "duplicate_bars": len(ordered) - len(unique),
               "spot_valid": price(inp.spot), "futures_quality": flow["quality"],
               "chain_usable": usable, "engine_health_may_signal": inp.health_may_signal,
               "data_quality_score": summary["data_quality_score"]}
    return _record(inp, groups, summary, quality, level_result, cfg)


def _v(groups, g, name):
    item = groups[g].get(name)
    return item.value if item is not None and item.ok else None


def _record(inp, groups, summary, quality, level_result, cfg) -> dict:
    g = groups
    sweep, fvg, ifvg = (g["levels"][k] for k in ("sweep_state", "fvg_state", "ifvg_state"))
    flat = {
        "session_date": inp.session_date,
        "cycle_timestamp": inp.cycle_timestamp.isoformat(),
        "candle_start": inp.candle_start.isoformat(),
        "engine_version": inp.engine_version,
        "evidence_version": EVIDENCE_VERSION,
        "config_fingerprint": cfg.fingerprint(),
        "mode": "SHADOW",
        "existing_signal": inp.existing_candidate,
        "existing_filtered_candidate": inp.existing_filtered_candidate,
        "existing_signal_score": {"bullish": inp.existing_score_bull, "bearish": inp.existing_score_bear},
        "existing_final_decision": inp.existing_decision,
        "spot": inp.spot if price(inp.spot) else None,
        "futures": _v(g, "futures", "futures_close"),
        "structure_regime": _v(g, "structure", "regime"),
        "trend_efficiency": _v(g, "structure", "trend_efficiency"),
        "ema20_slope": _v(g, "structure", "ema20_slope"),
        "nearest_reference_level": _v(g, "levels", "nearest_reference_level"),
        "level_interaction": _v(g, "levels", "level_interaction"),
        "sweep_state": (sweep.value or {}).get("state") if sweep.ok else None,
        "fvg_state": ({"active_count": fvg.value["active_count"]} if fvg.ok else None),
        "ifvg_state": (ifvg.value or {}).get("state") if ifvg.ok else None,
        "pivot_P_distance": _v(g, "structure", "pivot_p_distance"),
        "pivot_R1_distance": _v(g, "structure", "pivot_r1_distance"),
        "pivot_S1_distance": _v(g, "structure", "pivot_s1_distance"),
        "futures_rvol": _v(g, "futures", "futures_rvol"),
        "order_flow_state": _v(g, "order_flow", "absorption_state"),
        "order_flow_data_quality": quality["futures_quality"],
        "OBI": _v(g, "order_flow", "obi"),
        "price_efficiency": _v(g, "order_flow", "price_efficiency"),
        "VIX": _v(g, "volatility", "india_vix"),
        "VIX_change": _v(g, "volatility", "vix_change_15m"),
        "ATM_IV": _v(g, "volatility", "atm_iv"),
        "IV_change": _v(g, "volatility", "atm_iv_change"),
        "RV": _v(g, "volatility", "rv_medium"),
        "IV_RV_ratio": _v(g, "volatility", "iv_rv_ratio"),
        "CE_volume_ratio": _v(g, "options", "option_volume_ratio_ce"),
        "PE_volume_ratio": _v(g, "options", "option_volume_ratio_pe"),
        "ce_volume_5m": _v(g, "options", "ce_volume_5m"),
        "pe_volume_5m": _v(g, "options", "pe_volume_5m"),
        "CE_OI": _v(g, "options", "total_near_ce_oi"),
        "PE_OI": _v(g, "options", "total_near_pe_oi"),
        "option_spread": _v(g, "options", "atm_spread_pct"),
        "bullish_evidence": summary["bullish_evidence"],
        "bearish_evidence": summary["bearish_evidence"],
        "conflict_score": summary["conflict_score"],
        "data_quality_score": summary["data_quality_score"],
        "shadow_recommendation": summary["shadow_recommendation"],
        "relation_to_existing": summary["relation_to_existing"],
        "gate_v1": gate.evaluate_evidence_gate(inp.existing_candidate, summary),
        "existing_entry_taken": inp.existing_entry_taken,
        "paper_trade_id": inp.paper_trade_id,
    }
    flat["groups"] = {name: group(items) for name, items in g.items()}
    flat["reference_levels"] = level_result["levels"]
    flat["summary"] = summary
    flat["data_quality"] = quality
    return flat


def log_line(record) -> str:
    return (f"EVIDENCE cycle={record['candle_start'][11:16]} regime={record['structure_regime']} "
            f"level={record['level_interaction']} futures_rvol={_fmt(record['futures_rvol'])} "
            f"order_flow={record['order_flow_state']} vol={record['groups']['volatility'].get('vol_regime', {}).get('value')} "
            f"conflict={record['conflict_score']:.2f} quality={record['data_quality_score']:.2f} "
            f"shadow={record['shadow_recommendation']} mode=SHADOW")


def _fmt(value):
    return "NA" if value is None else f"{value:.2f}"


def ai_context_block(record) -> dict:
    """Compact, summarised evidence for an AI reviewer (no raw ticks or depth).

    NOT wired into the AI payload in v1: the AI input is part of the decision, and
    the frozen decision-input recorder cannot store it, so adding it would break
    replay reproducibility and the shadow invariance criterion. A later release
    must record this block alongside the decision before it is sent."""
    g = record["groups"]
    pick = lambda grp, name: g[grp].get(name, {}).get("value")
    return {"MARKET_EVIDENCE": {
        "note": ("These are experimental context features. They are not proven alpha. "
                 "Do not override hard rules based on them."),
        "structure": {"regime": record["structure_regime"], "level_interaction": record["level_interaction"],
                      "ema20_slope": record["ema20_slope"], "trend_efficiency": record["trend_efficiency"]},
        "futures": {"rvol": record["futures_rvol"],
                    "spot_futures_agree": pick("futures", "spot_futures_direction_agreement")},
        "order_flow": {"state": record["order_flow_state"], "confidence": "LOW",
                       "data_status": record["order_flow_data_quality"]},
        "volatility": {"regime": pick("volatility", "vol_regime"), "iv_rv_ratio": record["IV_RV_ratio"]},
        "options": {"call_volume_ratio": record["CE_volume_ratio"], "spread_pct": record["option_spread"]},
        "conflicts": record["summary"]["contradictions"],
    }}


class MarketEvidenceRecorder:
    """Background shadow recorder. Never raises into the caller."""

    def __init__(self, settings, day: str, day_folder, *, thresholds=None, tick_root=TICK_ROOT,
                 research_root=None, version=None):
        self.settings = settings
        self.day = day
        self.day_folder = Path(day_folder)
        # No file I/O here: this runs on the runner thread. The threshold file and the
        # deploy checkpoint are read by the worker on its first cycle (_ensure_ready).
        self.cfg = thresholds
        self.tick_root = Path(tick_root)
        self.research_root = Path(research_root) if research_root else _research_root()
        self.version = version
        self.queue = queue.Queue(maxsize=QUEUE_MAX)
        self.stats = {"submitted": 0, "dropped": 0, "written": 0, "duplicates": 0, "out_of_order": 0,
                      "errors": 0, "last_error": None, "last_cycle": None, "last_seconds": None}
        self.state = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="market-evidence", daemon=True)
        self._thread.start()

    # Engine thread ---------------------------------------------------------
    def submit(self, inp: MarketEvidenceInput) -> bool:
        try:
            self.queue.put_nowait(inp)
            self.stats["submitted"] += 1
            return True
        except queue.Full:
            self.stats["dropped"] += 1
            return False

    # Worker thread ----------------------------------------------------------
    def _run(self):
        while not (self._stop.is_set() and self.queue.empty()):
            try:
                inp = self.queue.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                self.process(inp)
            except Exception as error:               # never disturbs trading
                self.stats["errors"] += 1
                self.stats["last_error"] = type(error).__name__
                LOGGER.exception("Market evidence cycle failed; engine unaffected")

    def _ensure_ready(self):
        if self.cfg is None:
            self.cfg = evidence_config.load(getattr(self.settings.market_evidence, "config_path", "") or None)
        if self.version is None:
            self.version = engine_version()

    def process(self, inp: MarketEvidenceInput):
        import time
        from dataclasses import replace as _replace
        started = time.monotonic()
        self._ensure_ready()
        if not inp.engine_version:
            inp = _replace(inp, engine_version=self.version)
        if self.state is None or self.state.day != inp.session_date:
            # Each session writes to its own folder, even if the process outlives a day roll.
            folder = (self.day_folder if inp.session_date == self.day
                      else Path(self.settings.storage.data_path()) / inp.session_date)
            self.state = SessionState(inp.session_date, folder, self.settings.storage.data_path(),
                                      self.cfg, self.research_root, self.tick_root)
        stamp = inp.cycle_timestamp.isoformat()
        if stamp in self.state.recorded:
            self.stats["duplicates"] += 1
            return None
        if self.state.last_cycle is not None and inp.cycle_timestamp <= self.state.last_cycle:
            self.stats["out_of_order"] += 1
            return None
        record = evaluate(inp, self.state, self.cfg, self.tick_root)
        self._append(record, self.state.day_folder)
        self.state.recorded.add(stamp)
        self.state.last_cycle = inp.cycle_timestamp
        self.stats["written"] += 1
        self.stats["last_cycle"] = stamp
        self.stats["last_seconds"] = round(time.monotonic() - started, 3)
        LOGGER.info(log_line(record))
        return record

    def _append(self, record, folder):
        folder = Path(folder)
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / FILE_NAME
        line = json.dumps(record, separators=(",", ":"), default=str) + "\n"
        with open(path, "a+b") as handle:
            # A crash can leave an unterminated last line. Isolate it with a newline
            # (existing bytes are never changed) so this record stays parseable.
            handle.seek(0, os.SEEK_END)
            if handle.tell() > 0:
                handle.seek(-1, os.SEEK_END)
                if handle.read(1) != b"\n":
                    handle.seek(0, os.SEEK_END)
                    handle.write(b"\n")
            handle.seek(0, os.SEEK_END)
            handle.write(line.encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())

    def status(self):
        return dict(self.stats, mode="shadow", queue_depth=self.queue.qsize(),
                    alive=self._thread.is_alive(), evidence_version=EVIDENCE_VERSION)

    def close(self, timeout=2.0):
        self._stop.set()
        self._thread.join(timeout=timeout)
        return not self._thread.is_alive()


def _research_root():
    """Where research/orderflow_bars.py writes its CSVs: <project>/data/research (hard-coded there)."""
    from app.config.settings import PROJECT_ROOT
    return PROJECT_ROOT / "data" / "research"


def build(settings, day: str, day_folder):
    """Recorder for the configured mode, or (None, reason). Never raises."""
    mode = settings.market_evidence.effective_mode
    if mode == "off":
        return None, "MARKET_EVIDENCE_MODE=off"
    try:
        return MarketEvidenceRecorder(settings, day, day_folder), None
    except Exception as error:
        return None, f"market evidence unavailable ({type(error).__name__})"
