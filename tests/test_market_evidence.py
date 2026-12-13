"""Market Evidence Layer v1: feature definitions, data-quality handling, recorder
safety, and the hard acceptance criterion that SHADOW mode leaves every existing
engine decision identical."""

import copy
import json
import math
import time as clock
import types
from dataclasses import replace
from datetime import date, datetime, time, timedelta

import pytest

from app.config.settings import ConfigurationError, MarketEvidenceConfig, load_settings
from app.market_data.models import (OptionChainSnapshot, OptionLeg, OptionMetrics,
                                    OptionStrike, OptionType)
from app.market_evidence import config as evidence_config
from app.market_evidence import futures_flow, gate, levels, options_context, scorer, structure, volatility
from app.market_evidence.models import (AVAILABLE, INVALID, MISSING, STALE, Bar, MarketEvidenceInput,
                                        Obs, ok, ratio)
from app.market_evidence.recorder import (FILE_NAME, MarketEvidenceRecorder, SessionState, ai_context_block,
                                          capture, evaluate)
from app.utils.time_utils import IST

CFG = evidence_config.EvidenceThresholds()
DAY = date(2026, 11, 4)
PREV = date(2026, 11, 3)


def at(day, hh, mm):
    return datetime(day.year, day.month, day.day, hh, mm, tzinfo=IST)


def bars_from(day, ohlc, start=(9, 15)):
    moment = at(day, *start)
    out = []
    for o, h, l, c in ohlc:
        out.append(Bar(moment, o, h, l, c))
        moment += timedelta(minutes=5)
    return out


def flat_day(day, price=100.0, n=75, step=0.0):
    rows, p = [], price
    for i in range(n):
        c = p + step * (1 if i % 2 == 0 else -1)
        rows.append((p, max(p, c) + 1, min(p, c) - 1, c))
        p = c
    return bars_from(day, rows)


def trend_day(day, price=100.0, n=40, up=2.0, down=-1.0):
    rows, p = [], price
    for i in range(n):
        c = p + (up if i % 3 else down)
        rows.append((p, max(p, c) + 0.5, min(p, c) - 0.5, c))
        p = c
    return bars_from(day, rows)


def leg(kind, **kw):
    return OptionLeg(instrument_key=f"NSE_FO|{kind}{kw.get('strike', 0)}", option_type=OptionType.CE if kind == "CE" else OptionType.PE,
                     **{k: v for k, v in kw.items() if k != "strike"})


def chain_at(moment, spot=24000.0, volume=1000.0, expiry="2026-11-04", iv=14.0, bid=99.0, ask=100.0):
    strikes = []
    for k in range(-4, 5):
        strike = 24000.0 + 50 * k
        strikes.append(OptionStrike(strike=strike, expiry=expiry,
                                    call=leg("CE", strike=strike, volume=volume, open_interest=1000.0, implied_volatility=iv,
                                             bid_price=bid, ask_price=ask, delta=0.5, theta=-10.0, vega=8.0),
                                    put=leg("PE", strike=strike, volume=volume, open_interest=1200.0, implied_volatility=iv + 1,
                                            bid_price=bid, ask_price=ask, delta=-0.5, theta=-10.0, vega=8.0)))
    return OptionChainSnapshot(underlying_key="NSE_INDEX|Nifty 50", expiry=expiry, fetched_at=moment,
                               spot=spot, strikes=tuple(strikes))


def make_input(bars, *, spot=None, chain=None, vix=13.0, futures_key=None, candidate="NO_TRADE", now=None,
               metrics=None, pct=50.0):
    last = bars[-1]
    now = now or last.start + timedelta(minutes=5, seconds=2)
    return MarketEvidenceInput(session_date=last.start.date().isoformat(), cycle_timestamp=now,
                               candle_start=last.start, spot=spot if spot is not None else last.close,
                               bars=tuple(bars), chain=chain, chain_stale_seconds=120,
                               option_metrics=metrics, vix=vix, vix_percentile=pct, vix_history_days=250,
                               futures_key=futures_key, existing_candidate=candidate)


def state_for(tmp_path, day=DAY, research=None):
    folder = tmp_path / "data" / day.isoformat()
    return SessionState(day.isoformat(), folder, tmp_path / "data", CFG, research or tmp_path / "research",
                        tmp_path / "ticks")


# ---------------------------------------------------------------- structure

def test_standard_pivots_from_the_previous_session():
    prev = bars_from(PREV, [(100, 110, 95, 105), (105, 120, 100, 108)])
    today = bars_from(DAY, [(108, 109, 107, 108)])
    f = structure.compute(prev + today, DAY, CFG)["features"]
    h, l, c = 120, 95, 108
    p = (h + l + c) / 3
    assert f["pivot_p"].value == pytest.approx(p)
    assert f["pivot_r1"].value == pytest.approx(2 * p - l)
    assert f["pivot_s1"].value == pytest.approx(2 * p - h)
    assert f["pivot_r2"].value == pytest.approx(p + (h - l))
    assert f["pivot_s2"].value == pytest.approx(p - (h - l))
    assert f["pdh"].value == 120 and f["pdl"].value == 95 and f["prev_close"].value == 108
    assert f["pivot_p_side"].value == ("ABOVE" if 108 > p else "BELOW")


def test_a_holiday_gap_uses_the_last_available_session_not_a_calendar_day():
    friday = date(2026, 10, 30)
    prev = bars_from(friday, [(100, 130, 90, 120)])
    today = bars_from(DAY, [(120, 121, 119, 120)])
    f = structure.compute(prev + today, DAY, CFG)["features"]
    assert f["pdh"].value == 130 and f["prev_close"].value == 120


def test_ema_slope_and_alignment_need_enough_history_and_are_never_zero_filled():
    short = trend_day(DAY, n=20)
    f = structure.compute(short, DAY, CFG)["features"]
    assert f["ema20_slope"].status == MISSING and f["ema_alignment"].status == MISSING
    long = trend_day(PREV, n=75) + trend_day(DAY, price=trend_day(PREV, n=75)[-1].close, n=30)
    f = structure.compute(long, DAY, CFG)["features"]
    closes = [b.close for b in long]
    series = structure.ema_series(closes, 20)
    assert f["ema20_slope"].value == pytest.approx((series[-1] - series[-4]) / 3)
    assert f["ema20_slope"].value > 0 and f["ema_alignment"].value == "BULLISH"


def test_efficiency_ratio_is_zero_to_one_and_undefined_for_a_flat_window():
    assert structure.efficiency_ratio([1, 2, 3, 4], 3) == pytest.approx(1.0)
    assert structure.efficiency_ratio([1, 2, 1, 2, 1], 4) == pytest.approx(0.0)
    assert structure.efficiency_ratio([5, 5, 5, 5], 3) is None          # zero path: no division
    assert structure.efficiency_ratio([1, 2], 3) is None                 # insufficient history


def test_atr_and_range_expansion():
    bars = flat_day(DAY, n=30)
    trs = structure.true_ranges(bars)
    assert structure.atr(bars, 14) == pytest.approx(sum(trs[-14:]) / 14)
    big = bars[:-1] + [Bar(bars[-1].start, 100, 110, 90, 100)]
    f = structure.compute(big, DAY, CFG)["features"]
    assert f["range_expansion"].value == pytest.approx(20 / 2)          # median range of flat bars is 2


def test_first_bars_of_a_session_report_missing_not_zero():
    today = bars_from(DAY, [(100, 101, 99, 100), (100, 102, 99, 101)])
    f = structure.compute(today, DAY, CFG)["features"]
    assert f["opening_range_high"].status == MISSING
    assert f["trend_efficiency"].status == MISSING
    assert f["pdh"].status == MISSING and f["pdh"].value is None
    assert f["regime"].status == MISSING


def test_opening_range_break_direction_and_age():
    rows = [(100, 102, 99, 101), (101, 103, 100, 102), (102, 103, 101, 102),   # OR 99-103
            (102, 104, 101, 103.5), (103.5, 105, 103, 104), (104, 105, 103, 104)]
    f = structure.compute(bars_from(DAY, rows), DAY, CFG)["features"]
    assert f["opening_range_high"].value == 103 and f["opening_range_low"].value == 99
    assert f["or_break_direction"].value == "UP" and f["or_break_age_bars"].value == 2


# -------------------------------------------------------- levels / sweeps

def level_bars(rows):
    return bars_from(DAY, rows)


def test_acceptance_needs_a_buffered_close_and_a_confirming_bar():
    rows = [(95, 96, 94, 95), (95, 99, 94, 98), (98, 106, 97, 105), (105, 107, 103, 106)]
    state = levels.interaction(level_bars(rows), 100.0, 0, atr=5.0, cfg=CFG)
    assert state["state"] == "ACCEPTED_ABOVE"
    pending = levels.interaction(level_bars(rows[:3]), 100.0, 0, atr=5.0, cfg=CFG)
    assert pending["state"] == "BREAK_PENDING"                          # no confirming bar yet


def test_rejection_and_sweep_from_below_record_but_do_not_imply_reversal():
    rows = [(95, 96, 94, 95), (95, 103, 94, 98)]                        # traded above 100, closed back below
    state = levels.interaction(level_bars(rows), 100.0, 0, atr=5.0, cfg=CFG)
    assert state["state"] == "REJECTED_FROM_BELOW" and state["sweep"] is True
    assert state["break_distance_points"] == pytest.approx(3.0)
    assert state["time_to_reclaim_bars"] == 0 and state["close_back_inside"] is True
    assert state["break_distance_atr"] == pytest.approx(0.6)


def test_a_late_return_is_a_rejection_but_never_a_sweep():
    rows = [(95, 96, 94, 95), (95, 101, 94, 100.5), (100.5, 101.5, 100, 101), (101, 102, 100, 101),
            (101, 101.5, 99, 99.5)]
    state = levels.interaction(level_bars(rows), 100.0, 0, atr=50.0, cfg=CFG)   # big ATR: never "clear"
    assert state["state"] == "REJECTED_FROM_BELOW"
    assert state["within_reject_window"] is False and state["sweep"] is False


def test_rejection_from_above_mirrors_and_approach_and_unknown():
    rows = [(105, 106, 104, 105), (105, 106, 97, 102)]
    assert levels.interaction(level_bars(rows), 100.0, 0, atr=5.0, cfg=CFG)["state"] == "REJECTED_FROM_ABOVE"
    near = [(102, 102.5, 101, 101.2)]
    assert levels.interaction(level_bars(near), 100.0, 0, atr=5.0, cfg=CFG)["state"] == "APPROACH"
    assert levels.interaction(level_bars(near), 100.0, 0, atr=None, cfg=CFG)["state"] == "UNKNOWN"


def test_swings_are_confirmed_only_after_strength_bars():
    rows = [(100, 101, 99, 100), (100, 102, 99, 101), (101, 110, 100, 105), (105, 106, 101, 102),
            (102, 103, 100, 101)]
    swings = levels.confirmed_swings(level_bars(rows), 2)
    assert (2, 110, True) in swings
    assert levels.confirmed_swings(level_bars(rows[:4]), 2) == []          # not yet confirmed


def test_bullish_fvg_fill_violation_and_ifvg_retest():
    rows = [(100, 101, 99, 100.5), (100.5, 106, 100, 105.5), (105.5, 108, 104, 107),   # gap 101-104
            (107, 107.5, 103, 103.5),                                   # retest into zone
            (103.5, 104, 99, 99.5),                                     # close below 101: violated
            (99.5, 101.5, 99, 101)]                                     # back up to 101: IFVG retest
    gaps = levels.fvgs(level_bars(rows), atr=5.0, cfg=CFG)
    g = gaps[0]
    assert g["direction"] == "BULLISH" and g["lower"] == 101 and g["upper"] == 104
    assert g["retest"] is True and g["active"] is False and g["break_index"] == 4 and g["retest_index"] == 5
    assert g["filled_percent"] == pytest.approx(1.0)


def test_fvg_and_ifvg_never_vote_or_trade():
    votes = scorer.family_votes({"levels": {"fvg_state": ok({"active_count": 3}),
                                            "ifvg_state": ok({"state": "RETESTED"})}}, CFG)
    assert set(votes) == {"TREND", "LEVELS", "FUTURES", "ORDER_FLOW"}


# ------------------------------------------------------- futures / order flow

def frame(t, ltp, vtt, bid, ask, bq=100, aq=100, oi=1000.0):
    return {"recv": t.isoformat(timespec="milliseconds"), "ltp": ltp, "vtt": vtt, "oi": oi,
            "depth": [[bq, bid, aq, ask]] + [[50, bid - i, 50, ask + i] for i in range(1, 5)]}


def write_frames(path, frames):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        for f in frames:
            handle.write(json.dumps(f) + "\n")


def buying_bar(start, n=60, base=24000.0, step=0.5, vtt0=1000):
    out, vtt = [], vtt0
    for i in range(n):
        p = base + i * step
        vtt += 65
        out.append(frame(start + timedelta(seconds=5 * i), p + 0.5, vtt, p, p + 0.5, bq=300, aq=100))
    return out


def test_tape_signs_volume_by_previous_quote_and_never_reads_past_the_cutoff(tmp_path):
    start = at(DAY, 10, 0)
    path = tmp_path / "ticks.jsonl"
    write_frames(path, buying_bar(start))
    write_frames(path, [frame(start + timedelta(minutes=6), 1.0, 10 ** 9, 0.5, 1.0)])   # future frame
    tape = futures_flow.FuturesTape(path)
    tape.advance(start + timedelta(minutes=5))
    bar = tape.bar(start)
    assert bar["vol"] == 59 * 65 and bar["buy"] == bar["vol"] and bar["sell"] == 0
    assert len(tape.pending) == 1                                     # held back, not consumed
    assert tape.bar(start + timedelta(minutes=5)) is None


def test_a_torn_last_line_waits_and_out_of_order_frames_are_rejected(tmp_path):
    start = at(DAY, 10, 0)
    path = tmp_path / "t.jsonl"
    write_frames(path, buying_bar(start, n=5))
    with open(path, "a", encoding="utf-8") as handle:
        handle.write('{"recv": "2026-11-04T10:00:3')                  # writer mid-line
    tape = futures_flow.FuturesTape(path)
    tape.advance(start + timedelta(minutes=5))
    assert tape.torn_lines == 0 and tape.remainder
    tape._consume({"t": start, "recv": start.isoformat(), "ltp": 1})
    assert tape.out_of_order == 1


def test_obi_and_price_efficiency_and_absorption_classification(tmp_path):
    start = at(DAY, 10, 0)
    path = futures_flow.tick_path(tmp_path, DAY.isoformat(), "NSE_FO|1")
    # Continuous tape: the second bar picks up where the first ended (price and vtt).
    write_frames(path, buying_bar(start - timedelta(minutes=5), base=23990)
                 + buying_bar(start, base=24020, vtt0=1000 + 60 * 65))
    bars = flat_day(DAY, price=24000, n=10)
    inp = make_input(bars[:10], futures_key="NSE_FO|1", now=start + timedelta(minutes=5, seconds=1))
    inp = replace(inp, candle_start=start)
    tape = futures_flow.FuturesTape(path)
    out = futures_flow.compute(tape, inp, bars, atr=10.0, baseline={}, cfg=CFG)
    flow = out["order_flow"]
    assert flow["obi"].value == pytest.approx((300 + 200 - 100 - 200) / (300 + 200 + 100 + 200))
    assert flow["imbalance"].value == pytest.approx(1.0)
    move_atr = (24020 + 59 * 0.5 + 0.5 - (24020 + 0.5)) / 10.0
    assert flow["price_efficiency"].value == pytest.approx(move_atr / 1.0)
    assert flow["absorption_state"].value == "BUY_PRESSURE_EFFECTIVE"
    assert flow["aggressor_method"].value == futures_flow.AGGRESSOR_METHOD
    assert flow["true_trade_by_trade_delta"].status == "UNSUPPORTED"
    # Same buying with a tiny move = absorbed; a big ATR shrinks the move.
    tape2 = futures_flow.FuturesTape(path)
    absorbed = futures_flow.compute(tape2, inp, bars, atr=1000.0, baseline={}, cfg=CFG)
    assert absorbed["order_flow"]["absorption_state"].value == "BUY_PRESSURE_ABSORBED"


def test_balanced_flow_leaves_efficiency_undefined_instead_of_dividing_by_zero(tmp_path):
    start = at(DAY, 10, 0)
    frames, vtt = [], 0
    for i in range(60):
        p = 24000.0
        vtt += 65
        frames.append(frame(start + timedelta(seconds=5 * i), p + (0.5 if i % 2 else 0), vtt, p, p + 0.5))
    path = futures_flow.tick_path(tmp_path, DAY.isoformat(), "NSE_FO|1")
    write_frames(path, frames)
    inp = replace(make_input(flat_day(DAY, n=10), futures_key="NSE_FO|1",
                             now=start + timedelta(minutes=5, seconds=1)), candle_start=start)
    out = futures_flow.compute(futures_flow.FuturesTape(path), inp, [], atr=10.0, baseline={}, cfg=CFG)
    assert out["order_flow"]["absorption_state"].value == "BALANCED"
    assert out["order_flow"]["price_efficiency"].status == MISSING


def _tick_day(root, day_str, bars_spec):
    """Write a recorder tick file: {(hh, mm): (n_frames, spacing_s, offset_s)} per 5m bar."""
    d = date.fromisoformat(day_str)
    frames, vtt = [], 1000
    for (hh, mm), (n, spacing, offset) in sorted(bars_spec.items()):
        for i in range(n):
            vtt += 65
            t = at(d, hh, mm) + timedelta(seconds=offset + spacing * i)
            frames.append(frame(t, 24000 + i * 0.5, vtt, 24000 + i * 0.5 - 0.5, 24000 + i * 0.5))
    write_frames(futures_flow.tick_path(root, day_str, "NSE_FO|1"), frames)


DAYS5 = ("2026-10-28", "2026-10-29", "2026-10-30", "2026-11-02", "2026-11-03")


def test_rvol_uses_same_clock_prior_sessions_only(tmp_path):
    ticks = tmp_path / "ticks"
    for i, day in enumerate(DAYS5):
        _tick_day(ticks, day, {(10, 0): (60 + 10 * i, 5 * 60 / (60 + 10 * i), 0)})
    _tick_day(ticks, "2026-11-04", {(10, 0): (300, 1, 0)})               # today: never in its own baseline
    base = futures_flow.rvol_baseline(ticks, tmp_path / "cache", "2026-11-04", CFG)
    assert len(base["10:00"]) == 5 and sorted(base["10:00"]) == base["10:00"]   # grows with frame count
    assert all(v < 300 * 65 for v in base["10:00"])
    assert (tmp_path / "cache" / "2026-10-28.json").exists()           # cached per day


def test_missing_futures_feed_and_stale_futures_are_labelled(tmp_path):
    bars = flat_day(DAY, n=10)
    out = futures_flow.compute(None, make_input(bars), bars, 10.0, {}, CFG)
    assert all(o.status == MISSING for o in out["futures"].values())
    path = futures_flow.tick_path(tmp_path, DAY.isoformat(), "NSE_FO|1")
    write_frames(path, buying_bar(at(DAY, 9, 20), n=5))
    out = futures_flow.compute(futures_flow.FuturesTape(path), make_input(bars, futures_key="NSE_FO|1"),
                               bars, 10.0, {}, CFG)
    assert out["quality"] == "STALE" and out["futures"]["futures_rvol"].status == STALE


def test_missing_depth_gives_missing_obi_not_zero(tmp_path):
    start = at(DAY, 10, 0)
    frames = [{"recv": (start + timedelta(seconds=5 * i)).isoformat(), "ltp": 24000 + i, "vtt": 65 * i,
               "depth": []} for i in range(60)]
    path = futures_flow.tick_path(tmp_path, DAY.isoformat(), "NSE_FO|1")
    write_frames(path, frames)
    inp = replace(make_input(flat_day(DAY, n=10), futures_key="NSE_FO|1",
                             now=start + timedelta(minutes=5, seconds=1)), candle_start=start)
    out = futures_flow.compute(futures_flow.FuturesTape(path), inp, [], 10.0, {}, CFG)
    assert out["order_flow"]["obi"].status == MISSING and out["order_flow"]["obi"].value is None


# ---------------------------------------------------------- volatility / options

class _State:
    def __init__(self):
        from collections import deque
        self.vix_history = deque()
        self.last_iv = None


def test_iv_rv_ratio_handles_missing_iv_and_uses_documented_horizons():
    bars = trend_day(PREV, n=75) + trend_day(DAY, price=trend_day(PREV, n=75)[-1].close, n=30)
    struct = structure.compute(bars, DAY, CFG)
    inp = make_input(bars, metrics=OptionMetrics(atm_iv=15.0, atm_call_iv=14.5, atm_put_iv=15.5),
                     chain=chain_at(bars[-1].start + timedelta(minutes=5)))
    out = volatility.compute(inp, struct, _State(), True, 24000.0, CFG)
    rv = struct["features"]["rv_medium"].value
    assert out["iv_rv_ratio"].value == pytest.approx(15.0 / rv)
    assert out["rv_iv_ratio"].value == pytest.approx(rv / 15.0)
    no_iv = volatility.compute(replace(inp, option_metrics=OptionMetrics()), struct, _State(), True, 24000.0, CFG)
    assert no_iv["atm_iv"].status == MISSING and no_iv["iv_rv_ratio"].status == MISSING


def test_vix_changes_need_earlier_observations_and_regimes_follow_percentiles():
    bars = trend_day(DAY, n=30)
    struct = structure.compute(bars, DAY, CFG)
    state = _State()
    first = volatility.compute(make_input(bars, vix=13.0), struct, state, False, None, CFG)
    assert first["vix_change_5m"].status == MISSING
    later = make_input(bars, vix=14.0, now=bars[-1].start + timedelta(minutes=10, seconds=2))
    second = volatility.compute(later, struct, state, False, None, CFG)
    assert second["vix_change_5m"].value == pytest.approx(1.0)
    high = volatility.compute(make_input(bars, pct=95.0), struct, _State(), False, None, CFG)
    assert high["vol_level"].value == "VOL_HIGH"
    none = volatility.compute(make_input(bars, vix=None), struct, _State(), False, None, CFG)
    assert none["india_vix"].status == MISSING and none["vol_level"].status == MISSING


def test_spread_pct_is_robust_to_bad_quotes():
    assert options_context.spread_pct(99.0, 101.0).value == pytest.approx(0.02)
    assert options_context.spread_pct(101.0, 99.0).status == INVALID          # crossed
    assert options_context.spread_pct(0.0, 1.0).status == INVALID
    assert options_context.spread_pct(None, 1.0).status == INVALID
    assert options_context.spread_pct(float("nan"), 1.0).status == INVALID


def test_option_volume_anomaly_by_side_against_same_clock_history(tmp_path):
    root = tmp_path / "data"
    for i, day in enumerate(("2026-10-28", "2026-10-29", "2026-10-30", "2026-11-02", "2026-11-03")):
        folder = root / day
        folder.mkdir(parents=True)
        lines = [json.dumps({"candle_start": f"{day}T10:00:00+05:30", "ce_volume_5m": 1000.0 * (i + 1),
                             "pe_volume_5m": 500.0}),
                 json.dumps({"candle_start": f"{day}T11:00:00+05:30", "ce_volume_5m": 9e9, "pe_volume_5m": 9e9})]
        (folder / FILE_NAME).write_text("\n".join(lines) + "\n", encoding="utf-8")
    base = options_context.volume_baseline(sorted(root.glob("*")), "10:00", 20)
    assert base["CE"] == [1000.0, 2000.0, 3000.0, 4000.0, 5000.0] and len(base["PE"]) == 5
    t0 = at(DAY, 10, 0)
    before = chain_at(t0, volume=1000.0)
    now = chain_at(t0 + timedelta(minutes=5), volume=2000.0)
    bars = flat_day(DAY, price=24000, n=10)
    inp = replace(make_input(bars, chain=now, now=t0 + timedelta(minutes=5, seconds=3)), candle_start=t0)
    out = options_context.compute(inp, before, base, CFG)
    assert out["ce_volume_5m"].value == pytest.approx(5 * 1000.0)            # 5 near-ATM strikes x 1000
    assert out["option_volume_ratio_ce"].value == pytest.approx(5000.0 / 3000.0)
    assert out["option_volume_ratio_pe"].value == pytest.approx(5000.0 / 500.0)
    reset = options_context.compute(inp, chain_at(t0, volume=9e9), base, CFG)
    assert reset["ce_volume_5m"].status == MISSING                          # decrease rejected, not clipped
    first = options_context.compute(inp, None, base, CFG)
    assert first["ce_volume_5m"].status == MISSING


def test_missing_or_stale_chain_and_expiry_transition():
    bars = flat_day(DAY, price=24000, n=10)
    out = options_context.compute(make_input(bars, chain=None), None, {}, CFG)
    assert out["atm_strike"].status == MISSING and out["ce_volume_5m"].value is None
    stale_chain = chain_at(bars[-1].start - timedelta(minutes=10))
    out = options_context.compute(make_input(bars, chain=stale_chain), None, {}, CFG)
    assert out["atm_strike"].status == MISSING and "old" in out["atm_strike"].reason
    expiry_day = options_context.compute(make_input(bars, chain=chain_at(bars[-1].start + timedelta(minutes=5),
                                                                           expiry="2026-11-04")), None, {}, CFG)
    assert expiry_day["expiry_day"].value is True and expiry_day["days_to_expiry"].value == 0
    after = options_context.compute(make_input(bars, chain=chain_at(bars[-1].start + timedelta(minutes=5),
                                                                      expiry="2026-11-11")), None, {}, CFG)
    assert after["expiry_day"].value is False and after["days_to_expiry"].value == 7


# ------------------------------------------------------------- scoring / gate

def groups_with(**values):
    g = {"structure": {}, "levels": {}, "futures": {}, "order_flow": {}, "volatility": {}, "options": {}}
    for key, value in values.items():
        grp, name = key.split("__")
        g[grp][name] = ok(value)
    return g


def test_correlated_trend_inputs_are_one_vote_and_contradictions_survive():
    g = groups_with(structure__regime="TRENDING_UP", structure__ema_alignment="BULLISH",
                    structure__ema20_slope=1.0, order_flow__absorption_state="BUY_PRESSURE_ABSORBED",
                    levels__level_interaction="ACCEPTED_BELOW_PDL")
    summary = scorer.summarise(g, "CALL_CANDIDATE", CFG)
    assert summary["family_votes"]["TREND"] == 1 and summary["bullish_evidence"] == 1.0
    assert summary["bearish_evidence"] == 1.0 and summary["conflict_score"] == 1.0
    assert "bullish trend but buy pressure absorbed" in summary["contradictions"]
    assert summary["views"]["order_flow"] == "BUY_PRESSURE_ABSORBED"         # not collapsed away


def test_low_quality_is_insufficient_data_and_relations_map_to_groups():
    summary = scorer.summarise(groups_with(structure__regime="TRENDING_UP"), "CALL_CANDIDATE", CFG)
    assert summary["shadow_recommendation"] == "INSUFFICIENT_DATA"
    assert summary["relation_to_existing"] == "INSUFFICIENT_DATA"
    assert scorer.relation_to_existing("BULLISH_SUPPORT", "CALL_CANDIDATE") == "SUPPORTS"
    assert scorer.relation_to_existing("BULLISH_SUPPORT", "PUT_CANDIDATE") == "CONFLICTS"
    assert scorer.relation_to_existing("CONFLICT", "PUT_CANDIDATE") == "CONFLICTS"
    assert scorer.relation_to_existing("NEUTRAL", "PUT_CANDIDATE") == "NEUTRAL"
    assert scorer.relation_to_existing("BULLISH_SUPPORT", "NO_TRADE") == "NO_CANDIDATE"


def test_the_v1_gate_is_always_neutral():
    for candidate in ("CALL_CANDIDATE", "PUT_CANDIDATE", "NO_TRADE"):
        for mode in ("shadow", "active_gate", "observe_gate"):
            assert gate.evaluate_evidence_gate(candidate, {"shadow_recommendation": "BEARISH_SUPPORT"}, mode) == "NEUTRAL"


def test_ratio_and_observation_guards():
    assert ratio(1.0, 0.0) is None and ratio(float("nan"), 1.0) is None and ratio(1.0, 2.0) == 0.5
    assert ok(float("nan")).status == INVALID and ok(float("inf")).value is None
    assert Obs().status == MISSING and Obs().value is None


# ------------------------------------------------------------- full evaluate

def test_evaluate_drops_invalid_bars_dedupes_and_never_turns_missing_into_zero(tmp_path):
    bars = flat_day(DAY, n=12)
    bad = bars[:5] + [Bar(bars[5].start, -1, 2, 1, 1), Bar(bars[6].start, float("nan"), 1, 1, 1)] + bars[7:]
    dup = bad + [bars[-1]]
    inp = make_input(dup, vix=None, chain=None)
    record = evaluate(inp, state_for(tmp_path), CFG, tmp_path / "ticks")
    assert record["data_quality"]["dropped_invalid_bars"] == 2
    assert record["data_quality"]["duplicate_bars"] == 1
    assert record["VIX"] is None and record["groups"]["volatility"]["india_vix"]["status"] == MISSING
    assert record["ATM_IV"] is None and record["futures_rvol"] is None
    assert record["shadow_recommendation"] == "INSUFFICIENT_DATA"
    assert record["gate_v1"] == "NEUTRAL"
    json.dumps(record, default=str)


def test_closing_auction_bars_are_flagged():
    bars = bars_from(DAY, [(100, 101, 99, 100)], start=(15, 15))
    record_quality = evaluate(make_input(bars), SessionState(DAY.isoformat(), "x", "y", CFG, "z", "no-ticks"), CFG, "t")
    assert record_quality["data_quality"]["closing_session_bar"] is True


def test_ai_context_block_is_compact_and_carries_the_warning(tmp_path):
    bars = trend_day(DAY, n=30)
    record = evaluate(make_input(bars), state_for(tmp_path), CFG, tmp_path)
    block = ai_context_block(record)["MARKET_EVIDENCE"]
    assert "not proven alpha" in block["note"] and "Do not override hard rules" in block["note"]
    assert len(json.dumps(block, default=str)) < 2000                      # no raw ticks or depth


# ------------------------------------------------------------- recorder

class _Settings:
    def __init__(self, root):
        self.storage = types.SimpleNamespace(data_path=lambda: root)
        self.market_evidence = MarketEvidenceConfig()


def test_recorder_writes_once_skips_duplicates_and_out_of_order_and_survives_restart(tmp_path):
    root = tmp_path / "data"
    folder = root / DAY.isoformat()
    rec = MarketEvidenceRecorder(_Settings(root), DAY.isoformat(), folder, thresholds=CFG,
                                 tick_root=tmp_path / "ticks", research_root=tmp_path / "research", version="test")
    bars = trend_day(DAY, n=30)
    a = rec.process(make_input(bars[:29]))
    b = rec.process(make_input(bars))
    assert a and b and rec.process(make_input(bars)) is None                # duplicate
    late = make_input(bars[:29], now=bars[28].start + timedelta(minutes=5, seconds=30))
    assert rec.process(late) is None                                        # older than the last cycle
    assert rec.stats["duplicates"] == 1 and rec.stats["out_of_order"] == 1
    rec.close()
    with open(folder / FILE_NAME, "a", encoding="utf-8") as handle:
        handle.write('{"cycle_timestamp": "torn')                           # crash mid-write
    restarted = MarketEvidenceRecorder(_Settings(root), DAY.isoformat(), folder, thresholds=CFG,
                                       tick_root=tmp_path / "ticks", research_root=tmp_path / "research", version="test")
    assert restarted.process(make_input(bars)) is None                      # already recorded before the crash
    restarted.close()
    lines = (folder / FILE_NAME).read_text(encoding="utf-8").splitlines()
    assert len([l for l in lines if l.startswith('{"session_date"')]) == 2


def test_slow_storage_never_blocks_the_engine_thread_and_drops_are_counted(tmp_path, monkeypatch):
    root = tmp_path / "data"
    rec = MarketEvidenceRecorder(_Settings(root), DAY.isoformat(), root / DAY.isoformat(), thresholds=CFG,
                                 tick_root=tmp_path, research_root=tmp_path, version="test")
    monkeypatch.setattr(rec, "_append", lambda record, folder: clock.sleep(1.0))
    bars = trend_day(DAY, n=30)
    started = clock.monotonic()
    for i in range(12):
        rec.submit(make_input(bars, now=bars[-1].start + timedelta(minutes=5, seconds=i)))
    assert clock.monotonic() - started < 0.2                                # submit never waits
    assert rec.stats["dropped"] >= 1 and rec.stats["submitted"] + rec.stats["dropped"] == 12
    rec._stop.set()


def test_worker_errors_are_counted_and_never_raised(tmp_path, monkeypatch):
    root = tmp_path / "data"
    rec = MarketEvidenceRecorder(_Settings(root), DAY.isoformat(), root / DAY.isoformat(), thresholds=CFG,
                                 tick_root=tmp_path, research_root=tmp_path, version="test")
    monkeypatch.setattr("app.market_evidence.recorder.evaluate", lambda *a, **k: 1 / 0)
    rec.submit(make_input(trend_day(DAY, n=30)))
    deadline = clock.monotonic() + 3
    while rec.stats["errors"] == 0 and clock.monotonic() < deadline:
        clock.sleep(0.02)
    assert rec.stats["errors"] == 1 and rec.stats["last_error"] == "ZeroDivisionError"
    assert rec.close()


# ------------------------------------------------------------- configuration

def test_mode_parsing_downgrades_gate_modes_and_rejects_unknown_values():
    assert load_settings(env_file=None, environ={"MARKET_EVIDENCE_MODE": "active_gate"}).market_evidence.effective_mode == "shadow"
    assert load_settings(env_file=None, environ={"MARKET_EVIDENCE_MODE": "off"}).market_evidence.effective_mode == "off"
    assert load_settings(env_file=None, environ={}).market_evidence.effective_mode == "shadow"
    with pytest.raises(ConfigurationError):
        load_settings(env_file=None, environ={"MARKET_EVIDENCE_MODE": "block"})
    with pytest.raises(ConfigurationError):
        load_settings(env_file=None, environ={"MARKET_EVIDENCE_AI_CONTEXT": "on"})


def test_threshold_file_rejects_unknown_keys_and_wrong_types(tmp_path):
    path = tmp_path / "t.json"
    path.write_text(json.dumps({"rvol_high": 2.0}), encoding="utf-8")
    assert evidence_config.load(path).rvol_high == 2.0
    assert evidence_config.load(path).fingerprint() != CFG.fingerprint()
    path.write_text(json.dumps({"rvol_hgih": 2.0}), encoding="utf-8")
    with pytest.raises(ValueError):
        evidence_config.load(path)
    path.write_text(json.dumps({"swing_strength": 2.5}), encoding="utf-8")
    with pytest.raises(ValueError):
        evidence_config.load(path)


# ------------------------------------------------- HARD ACCEPTANCE: shadow invariance

def _decision_trace(engine, result):
    position = engine.position
    return (str(result.decision), str(result.signal.candidate) if result.signal else None,
            tuple(result.notes), result.alert_sent,
            None if position is None else (position.position_id, position.is_open, position.remaining_quantity,
                                           position.stop_premium, position.trailing_stop, position.entry_premium,
                                           position.realised_pnl, position.exit_reason),
            engine.stats(), repr(engine.risk.state.__dict__))


def test_shadow_mode_leaves_every_engine_decision_identical(tmp_path):
    """Hard acceptance: identical inputs -> identical decisions, with or without the evidence layer."""
    from tests.test_engine import inputs_for, long_uptrend, make_engine

    candles = long_uptrend()
    plain, _, _ = make_engine(tmp_path / "plain")
    shadowed, _, _ = make_engine(tmp_path / "shadow")
    root = tmp_path / "evidence"
    rec = MarketEvidenceRecorder(_Settings(root), "2026-09-28", root / "2026-09-28", thresholds=CFG,
                                 tick_root=tmp_path, research_root=tmp_path, version="test")
    warm = 100
    traces_a, traces_b = [], []
    for i in range(warm, len(candles)):
        window = candles[:i + 1]
        inp_a, inp_b = inputs_for(window), inputs_for(window)
        result_a = plain.run_cycle(inp_a, new_candles=[window[-1]])
        result_b = shadowed.run_cycle(inp_b, new_candles=[window[-1]])
        before = copy.deepcopy(_decision_trace(shadowed, result_b))
        record = rec.process(capture(inp_b, result_b, shadowed.settings, None, "test"))   # synchronous: worst case
        assert record is not None
        assert _decision_trace(shadowed, result_b) == before                 # evidence mutated nothing
        traces_a.append(_decision_trace(plain, result_a))
        traces_b.append(_decision_trace(shadowed, result_b))
    rec.close()
    assert traces_a == traces_b
    decisions = {t[0] for t in traces_a}
    assert len(traces_a) > 50 and len(decisions) >= 2                        # the trace exercised real decisions


def test_the_engine_and_ai_reviewer_never_import_the_evidence_layer():
    import inspect
    from app.analysis import ai_analyzer, signal_engine
    from app.engine import analysis_engine
    from app.risk import risk_engine
    for module in (analysis_engine, ai_analyzer, signal_engine, risk_engine):
        assert "market_evidence" not in inspect.getsource(module)


def test_runner_hook_swallows_failures_and_never_touches_the_result(tmp_path):
    from app.engine.runner import Runner as LiveRunner
    from tests.test_engine import inputs_for, long_uptrend, make_engine

    engine, _, _ = make_engine(tmp_path)
    candles = long_uptrend()
    inputs = inputs_for(candles[:120])
    result = engine.run_cycle(inputs, new_candles=[candles[119]])
    frozen = repr(result)
    broken = types.SimpleNamespace(submit=lambda inp: 1 / 0, version="x")
    fake = types.SimpleNamespace(settings=engine.settings, market_evidence=broken, market_evidence_reason=None,
                                 orderflow=None, day=date(2026, 9, 28), store=types.SimpleNamespace(root=tmp_path))
    LiveRunner._submit_market_evidence(fake, inputs, result)                 # must not raise
    assert repr(result) == frozen
    off = types.SimpleNamespace(settings=replace(engine.settings, market_evidence=MarketEvidenceConfig(mode="off")),
                                market_evidence=None, market_evidence_reason=None)
    LiveRunner._submit_market_evidence(off, inputs, result)
    assert off.market_evidence is None                                      # off builds nothing


def test_no_secret_reaches_an_evidence_record(tmp_path):
    from tests.test_engine import inputs_for, long_uptrend, make_engine, settings_for

    secret = "tok_SECRET_123456789"
    settings = replace(settings_for(tmp_path), upstox_access_token=secret, upstox_api_secret=secret)
    engine, _, _ = make_engine(tmp_path, settings=settings)
    candles = long_uptrend()
    inputs = inputs_for(candles[:120])
    result = engine.run_cycle(inputs, new_candles=[candles[119]])
    root = tmp_path / "ev"
    rec = MarketEvidenceRecorder(_Settings(root), "2026-09-28", root / "d", thresholds=CFG,
                                 tick_root=tmp_path, research_root=tmp_path, version="test")
    record = rec.process(capture(inputs, result, settings, None, "test"))
    rec.close()
    assert secret not in json.dumps(record, default=str)
    assert secret not in (rec.state.day_folder / FILE_NAME).read_text(encoding="utf-8")


# ------------------------------------------------------------- outcomes + evaluation

def _write_day(root, day, closes, candidate="CALL_CANDIDATE"):
    folder = root / day
    folder.mkdir(parents=True, exist_ok=True)
    rows = ["timestamp,instrument_key,interval_minutes,open,high,low,close,volume,turnover,tick_count,closed"]
    start = datetime.fromisoformat(f"{day}T14:30:00+05:30")
    for i, c in enumerate(closes):
        t = (start + timedelta(minutes=5 * i)).isoformat()
        rows.append(f"{t},NSE_INDEX|Nifty 50,5,{c},{c + 2},{c - 2},{c},0,0,0,true")
    (folder / "candles_5m.csv").write_text("\n".join(rows) + "\n", encoding="utf-8")
    record = {"session_date": day, "cycle_timestamp": f"{day}T14:35:02+05:30",
              "candle_start": f"{day}T14:30:00+05:30", "existing_signal": candidate,
              "relation_to_existing": "SUPPORTS", "data_quality": {}, "paper_trade_id": None}
    (folder / FILE_NAME).write_text(json.dumps(record) + "\n", encoding="utf-8")
    return folder


def test_outcomes_go_to_a_separate_write_once_file_and_stop_at_the_last_real_bar(tmp_path):
    from research import market_evidence_outcomes as mo
    folder = _write_day(tmp_path, "2026-11-04", [100 + i for i in range(15)])     # 14:30 .. 15:40
    before = (folder / FILE_NAME).read_bytes()
    labelled, state = mo.run("2026-11-04", tmp_path, tmp_path / "research")
    assert state == "labelled" and (folder / FILE_NAME).read_bytes() == before     # evidence untouched
    item = labelled[0]
    assert item["spot_return_5m"] == 1 and item["spot_return_30m"] == 6
    assert item["spot_return_60m"] is None                                        # 15:30 bar is past 15:10
    assert item["directional_30m"] == 6 and item["net_proxy_30m"] == pytest.approx(6 - mo.HURDLE[30])
    # Excursions use bars starting after the 14:35:02 decision (14:40 .. 15:00): low 100, high 108.
    assert item["MFE_30m"] == pytest.approx(8) and item["MAE_30m"] == pytest.approx(0)
    assert item["first_excursion_bar"] == "14:40" and item["first_outcome_bar"] == "14:35"
    assert mo.run("2026-11-04", tmp_path, tmp_path / "research")[1] == "already labelled (write-once)"


def test_evaluation_groups_candidates_and_warns_on_small_samples(tmp_path):
    from research import market_evidence_eval as me
    from research import market_evidence_outcomes as mo
    for i, day in enumerate(("2026-11-02", "2026-11-03", "2026-11-04")):
        _write_day(tmp_path, day, [100 + i * k for k in range(12)])
        mo.run(day, tmp_path, tmp_path / "research")
    rows = me.load(tmp_path)
    assert len(rows) == 3 and all(r["outcome"] for r in rows)
    text = "\n".join(me.report(rows, "test"))
    assert "SUPPORTS" in text and "TOO FEW: no conclusion" in text and "baseline current engine" in text


# ------------------------------------------------------------- Codex review (6 Nov) fixes

def test_a_new_session_writes_to_its_own_folder_after_a_day_roll(tmp_path):
    root = tmp_path / "data"
    rec = MarketEvidenceRecorder(_Settings(root), PREV.isoformat(), root / PREV.isoformat(), thresholds=CFG,
                                 tick_root=tmp_path, research_root=tmp_path, version="test")
    assert rec.process(make_input(trend_day(PREV, n=30)))
    assert rec.process(make_input(trend_day(DAY, n=30)))
    rec.close()
    assert len((root / PREV.isoformat() / FILE_NAME).read_text(encoding="utf-8").splitlines()) == 1
    assert len((root / DAY.isoformat() / FILE_NAME).read_text(encoding="utf-8").splitlines()) == 1


def test_a_torn_tail_is_isolated_so_the_next_record_stays_parseable(tmp_path):
    root = tmp_path / "data"
    folder = root / DAY.isoformat()
    folder.mkdir(parents=True)
    (folder / FILE_NAME).write_bytes(b'{"cycle_timestamp": "torn')            # crash mid-line
    rec = MarketEvidenceRecorder(_Settings(root), DAY.isoformat(), folder, thresholds=CFG,
                                 tick_root=tmp_path, research_root=tmp_path, version="test")
    assert rec.process(make_input(trend_day(DAY, n=30)))
    rec.close()
    lines = (folder / FILE_NAME).read_bytes().split(b"\n")
    assert lines[0] == b'{"cycle_timestamp": "torn'                           # existing bytes untouched
    assert json.loads(lines[1])["session_date"] == DAY.isoformat()


def test_option_volume_with_any_unusable_strike_pair_is_missing_not_zero():
    t0 = at(DAY, 10, 0)
    before = chain_at(t0, volume=1000.0)
    rows = list(chain_at(t0 + timedelta(minutes=5), volume=2000.0).strikes)
    atm_index = next(i for i, r in enumerate(rows) if r.strike == 24000.0)
    rows[atm_index] = replace(rows[atm_index], call=replace(rows[atm_index].call, volume=None))
    now = replace(chain_at(t0 + timedelta(minutes=5)), strikes=tuple(rows))
    inp = replace(make_input(flat_day(DAY, price=24000, n=10), chain=now, now=t0 + timedelta(minutes=5, seconds=3)),
                  candle_start=t0)
    out = options_context.compute(inp, before, {}, CFG)
    assert out["ce_volume_5m"].status == MISSING and out["ce_volume_5m"].value is None
    assert out["pe_volume_5m"].status == AVAILABLE                         # the other side is complete


def test_outcome_publish_retries_a_transient_windows_lock(tmp_path, monkeypatch):
    from research import market_evidence_outcomes as mo
    tmp, target = tmp_path / "x.tmp", tmp_path / "x.jsonl"
    tmp.write_text("{}\n", encoding="utf-8")
    real, calls = mo.os.replace, []
    def flaky(a, b):
        calls.append(1)
        if len(calls) < 3:
            raise PermissionError("locked")
        real(a, b)
    monkeypatch.setattr(mo.os, "replace", flaky)
    mo.replace_with_retry(tmp, target, sleep=lambda s: None)
    assert target.exists() and not tmp.exists() and len(calls) == 3


def test_a_paper_trade_counts_once_at_its_entry_cycle_only(tmp_path):
    from research import market_evidence_eval as me
    from research import market_evidence_outcomes as mo
    folder = _write_day(tmp_path, "2026-11-04", [100 + i for i in range(12)])
    rows = ["position_id,entry_premium,stop_premium,quantity,total_pnl,charges,highest_spot,lowest_spot,exit_reason,status",
            "P1,100,80,65,650,50,110,95,TARGET,CLOSED"]
    (folder / "paper_trades.csv").write_text("\n".join(rows) + "\n", encoding="utf-8")
    base = {"session_date": "2026-11-04", "existing_signal": "CALL_CANDIDATE", "relation_to_existing": "SUPPORTS",
            "data_quality": {}, "paper_trade_id": "P1"}
    entry = dict(base, cycle_timestamp="2026-11-04T14:35:02+05:30", candle_start="2026-11-04T14:30:00+05:30",
                 existing_entry_taken=True)
    hold = dict(base, cycle_timestamp="2026-11-04T14:40:02+05:30", candle_start="2026-11-04T14:35:00+05:30",
                existing_entry_taken=False, relation_to_existing="CONFLICTS")
    (folder / FILE_NAME).write_text(json.dumps(entry) + "\n" + json.dumps(hold) + "\n", encoding="utf-8")
    labelled, _ = mo.run("2026-11-04", tmp_path, tmp_path / "research")
    assert labelled[0]["trade"]["trade_R"] == pytest.approx(650 / (20 * 65))
    assert "trade" not in labelled[1]                                         # HOLD cycle: no trade label
    text = "\n".join(me.report(me.load(tmp_path), "t"))
    trade_lines = text.split("Paper entries taken (trade_R):")[1].split("2. Single")[0]
    assert "SUPPORTS" in trade_lines and "n=   1" in trade_lines
    assert [l for l in trade_lines.splitlines() if l.strip().startswith("CONFLICTS")][0].endswith("n=0")


def test_recorder_construction_does_no_file_io(tmp_path, monkeypatch):
    import app.market_evidence.recorder as rmod
    calls = []
    monkeypatch.setattr(rmod, "engine_version", lambda: calls.append("checkpoint") or "v")
    monkeypatch.setattr(rmod.evidence_config, "load", lambda path: calls.append("config") or CFG)
    rec = rmod.MarketEvidenceRecorder(_Settings(tmp_path / "data"), DAY.isoformat(), tmp_path / "data" / "d",
                                      tick_root=tmp_path, research_root=tmp_path)
    assert calls == []                                                        # nothing read on the runner thread
    record = rec.process(make_input(trend_day(DAY, n=30)))
    rec.close()
    assert sorted(calls) == ["checkpoint", "config"] and record["engine_version"] == "v"


# ------------------------------------------------------------- Codex round 3 fixes

def test_a_bar_whose_feed_stopped_mid_bar_is_missing_even_if_frames_resume_later(tmp_path):
    start = at(DAY, 10, 0)
    early = buying_bar(start, n=60)[:40]                                     # frames stop at 10:03:15
    later = buying_bar(start + timedelta(minutes=5), base=24030, vtt0=1000 + 41 * 65, n=10)
    path = futures_flow.tick_path(tmp_path, DAY.isoformat(), "NSE_FO|1")
    write_frames(path, early + later)
    inp = replace(make_input(flat_day(DAY, n=10), futures_key="NSE_FO|1",
                             now=start + timedelta(minutes=5, seconds=50)), candle_start=start)
    out = futures_flow.compute(futures_flow.FuturesTape(path), inp, [], 10.0, {}, CFG)
    assert out["quality"] == "MISSING" and "incomplete bar" in out["futures"]["futures_volume_5m"].reason
    assert out["order_flow"]["absorption_state"].status == MISSING


def test_outcomes_defer_instead_of_freezing_missing_inputs(tmp_path):
    from research import market_evidence_outcomes as mo
    folder = _write_day(tmp_path, "2026-11-04", [100 + i for i in range(12)])
    record = json.loads((folder / FILE_NAME).read_text(encoding="utf-8"))
    record["futures"] = 24000.0                                              # futures were recorded live
    (folder / FILE_NAME).write_text(json.dumps(record) + "\n", encoding="utf-8")
    labelled, state = mo.run("2026-11-04", tmp_path, tmp_path / "research")
    assert labelled is None and state.startswith("DEFERRED") and "order-flow bars" in state
    assert not (folder / mo.OUTCOMES).exists()                               # nothing frozen
    (tmp_path / "research" / "orderflow").mkdir(parents=True)
    (tmp_path / "research" / "orderflow" / "2026-11-04.csv").write_text(
        "time,close\n14:30,24000\n14:35,24004\n", encoding="utf-8")         # stops early: partial day
    assert "order-flow bars end at 14:35" in mo.run("2026-11-04", tmp_path, tmp_path / "research")[1]
    clocks = [f"{14 + (30 + 5 * i) // 60}:{(30 + 5 * i) % 60:02d}" for i in range(9)]   # 14:30 .. 15:10
    (tmp_path / "research" / "orderflow" / "2026-11-04.csv").write_text(
        "time,close\n" + "".join(f"{c},{24000 + 4 * i}\n" for i, c in enumerate(clocks)), encoding="utf-8")
    labelled, state = mo.run("2026-11-04", tmp_path, tmp_path / "research")
    assert state == "labelled" and labelled[0]["futures_return_5m"] == 4
    empty = tmp_path / "e"
    _write_day(empty, "2026-11-04", [])
    assert mo.run("2026-11-04", empty, empty / "r")[1] == "DEFERRED: missing 5m candles"


# ------------------------------------------------------------- Codex round 4 fixes

def test_volume_spanning_a_feed_outage_is_not_attributed_to_the_recovery_bar(tmp_path):
    start = at(DAY, 10, 5)
    before = [frame(at(DAY, 10, 0) + timedelta(seconds=5 * i), 24000, 1000 + 65 * i, 23999.5, 24000) for i in range(10)]
    after = buying_bar(start, base=24000, vtt0=500_000)                     # huge jump after a 4-min outage
    path = futures_flow.tick_path(tmp_path, DAY.isoformat(), "NSE_FO|1")
    write_frames(path, before + after)
    inp = replace(make_input(flat_day(DAY, n=12), futures_key="NSE_FO|1",
                             now=start + timedelta(minutes=5, seconds=1)), candle_start=start)
    tape = futures_flow.FuturesTape(path, max_gap_seconds=CFG.futures_max_gap_seconds)
    out = futures_flow.compute(tape, inp, [], 10.0, {}, CFG)
    assert out["futures"]["futures_volume_5m"].status == MISSING
    assert "feed outage" in out["futures"]["futures_volume_5m"].reason
    assert tape.bar(start)["vol"] < 500_000                                  # the jump itself was never added


def test_the_opening_auction_step_is_not_an_outage(tmp_path):
    preopen = [frame(at(DAY, 9, 8) + timedelta(seconds=i), 24000, 50_000, 23999.5, 24000) for i in range(3)]
    session = buying_bar(at(DAY, 9, 15), base=24000, vtt0=700_000)
    path = futures_flow.tick_path(tmp_path, DAY.isoformat(), "NSE_FO|1")
    write_frames(path, preopen + session)
    tape = futures_flow.FuturesTape(path, max_gap_seconds=CFG.futures_max_gap_seconds)
    tape.advance(at(DAY, 9, 20, ) + timedelta(seconds=1))
    bar = tape.bar(at(DAY, 9, 15))
    assert not bar.get("outage_increment") and bar["vol"] >= 700_000 - 50_000   # auction volume kept


def test_a_truncated_candle_file_defers_outcomes(tmp_path):
    from research import market_evidence_outcomes as mo
    _write_day(tmp_path, "2026-11-04", [100, 101])                          # stops at 14:35
    labelled, state = mo.run("2026-11-04", tmp_path, tmp_path / "research")
    assert labelled is None and "5m candles incomplete" in state


# ------------------------------------------------------------- Codex round 5 fix

def test_outcomes_are_anchored_to_the_decision_not_the_bar_close(tmp_path):
    from research import market_evidence_outcomes as mo
    folder = _write_day(tmp_path, "2026-11-04", [100 + i for i in range(12)])   # 14:30 .. 15:25
    on_time = json.loads((folder / FILE_NAME).read_text(encoding="utf-8"))
    on_time["spot"] = 100.5                                                    # price the decision saw
    delayed = dict(on_time, cycle_timestamp="2026-11-04T14:37:30+05:30", candle_start="2026-11-04T14:30:00+05:30",
                   spot=101.7)
    (folder / FILE_NAME).write_text(json.dumps(on_time) + "\n", encoding="utf-8")
    labelled, _ = mo.run("2026-11-04", tmp_path, tmp_path / "research")
    assert labelled[0]["first_outcome_bar"] == "14:35"
    assert labelled[0]["spot_return_5m"] == pytest.approx(101 - 100.5)       # from decision spot, not 100
    other = tmp_path / "late"
    folder2 = _write_day(other, "2026-11-04", [100 + i for i in range(12)])
    (folder2 / FILE_NAME).write_text(json.dumps(delayed) + "\n", encoding="utf-8")
    labelled, _ = mo.run("2026-11-04", other, other / "research")
    item = labelled[0]
    assert item["first_outcome_bar"] == "14:40"                               # 14:35 bar partly seen: skipped
    assert item["spot_return_5m"] == pytest.approx(102 - 101.7)               # close of the 14:40 bar
    assert item["up_15m"] == pytest.approx((104 + 2) - 101.7)                 # bars 14:40..14:50 only


# ------------------------------------------------------------- Codex round 6 fixes

def test_option_volume_is_missing_across_an_expiry_roll():
    t0 = at(DAY, 10, 0)
    before = chain_at(t0, volume=1000.0, expiry="2026-11-04")
    after = chain_at(t0 + timedelta(minutes=5), volume=2000.0, expiry="2026-11-11")
    inp = replace(make_input(flat_day(DAY, price=24000, n=10), chain=after,
                             now=t0 + timedelta(minutes=5, seconds=3)), candle_start=t0)
    out = options_context.compute(inp, before, {}, CFG)
    assert out["ce_volume_5m"].status == MISSING and "expiry changed" in out["ce_volume_5m"].reason


def test_futures_bar_without_cumulative_volume_is_missing_not_zero(tmp_path):
    start = at(DAY, 10, 0)
    frames = buying_bar(start)
    for f in frames:
        f["vtt"] = None
    path = futures_flow.tick_path(tmp_path, DAY.isoformat(), "NSE_FO|1")
    write_frames(path, frames)
    inp = replace(make_input(flat_day(DAY, n=10), futures_key="NSE_FO|1",
                             now=start + timedelta(minutes=5, seconds=1)), candle_start=start)
    out = futures_flow.compute(futures_flow.FuturesTape(path), inp, [], 10.0, {}, CFG)
    assert out["futures"]["futures_volume_5m"].status == MISSING
    assert "cumulative volume missing" in out["futures"]["futures_volume_5m"].reason


# ------------------------------------------------------------- Codex round 7 fixes

def test_a_missing_0915_bar_never_shifts_the_opening_range():
    rows = [(100, 102, 99, 101), (101, 103, 100, 102), (102, 103, 101, 102), (102, 104, 101, 103)]
    shifted = bars_from(DAY, rows, start=(9, 20))                          # 09:15 bar absent
    f = structure.compute(shifted, DAY, CFG)["features"]
    assert f["opening_range_high"].status == MISSING and "09:15" in f["opening_range_high"].reason
    assert structure.compute(shifted, DAY, CFG)["or"] is None              # no OR levels downstream


def test_rvol_baseline_uses_the_live_bar_rules_including_edge_coverage(tmp_path):
    ticks = tmp_path / "ticks"
    for i, day in enumerate(DAYS5):
        spec = {(10, 0): (60, 5, 0)}                                    # full coverage 10:00:00 .. 10:04:55
        if i == 0:
            spec = {(10, 0): (40, 3, 0)}                                # frames stop at 10:01:57: partial bar
        if i == 1:
            spec = {(10, 0): (40, 3, 180)}                              # frames start at 10:03: late leading edge
        _tick_day(ticks, day, spec)
    base = futures_flow.rvol_baseline(ticks, tmp_path / "cache", "2026-11-04", CFG)
    assert len(base["10:00"]) == 3                                      # both partial bars excluded


def test_pre_open_bars_never_enter_session_features(tmp_path):
    pre = bars_from(DAY, [(500, 600, 400, 500), (500, 500, 500, 500)], start=(9, 5))   # 09:05, 09:10 indicative
    session = bars_from(DAY, [(100, 102, 99, 101), (101, 103, 100, 102), (102, 103, 101, 102),
                              (102, 104, 101, 103)])
    prev = bars_from(PREV, [(90, 95, 85, 92)]) + bars_from(PREV, [(700, 800, 650, 700)], start=(9, 5))
    record = evaluate(make_input(prev + pre + session), state_for(tmp_path), CFG, tmp_path)
    s = record["groups"]["structure"]
    assert s["opening_range_high"]["value"] == 103 and s["opening_range_low"]["value"] == 99
    assert s["pdh"]["value"] == 95                                         # previous pre-open 800 ignored
    assert record["data_quality"]["outside_session_bars"] == 3


def test_evaluation_never_pools_different_evidence_configurations(tmp_path):
    from research import market_evidence_eval as me
    from research import market_evidence_outcomes as mo
    version, fingerprint = me.registered()
    for i, day in enumerate(("2026-11-03", "2026-11-04")):
        folder = _write_day(tmp_path, day, [100 + k for k in range(12)])
        record = json.loads((folder / FILE_NAME).read_text(encoding="utf-8"))
        record.update(evidence_version=version, config_fingerprint=fingerprint if i == 0 else "changed")
        (folder / FILE_NAME).write_text(json.dumps(record) + "\n", encoding="utf-8")
        mo.run(day, tmp_path, tmp_path / "research")
    text = "\n".join(me.by_configuration(me.load(tmp_path), "FORWARD"))
    assert f"[registered {version} / {fingerprint}]: 1 cycles" in text
    assert "OTHER configuration" in text and "changed: NOT the registered sample, never pooled]: 1 cycles" in text


def test_a_cumulative_volume_reset_makes_the_bar_missing(tmp_path):
    start = at(DAY, 10, 0)
    frames = buying_bar(start)
    for f in frames[30:]:
        f["vtt"] -= 2000                                                    # provider reset, then growth again
    path = futures_flow.tick_path(tmp_path, DAY.isoformat(), "NSE_FO|1")
    write_frames(path, frames)
    inp = replace(make_input(flat_day(DAY, n=10), futures_key="NSE_FO|1",
                             now=start + timedelta(minutes=5, seconds=1)), candle_start=start)
    out = futures_flow.compute(futures_flow.FuturesTape(path), inp, [], 10.0, {}, CFG)
    assert out["futures"]["futures_volume_5m"].status == MISSING
    assert "reset" in out["futures"]["futures_volume_5m"].reason


def test_futures_labels_stop_at_the_last_real_session_bar(tmp_path):
    from research import market_evidence_outcomes as mo
    folder = tmp_path / "2026-11-04"
    _write_day(tmp_path, "2026-11-04", [100 + i for i in range(12)])      # 14:30 .. 15:25
    record = json.loads((folder / FILE_NAME).read_text(encoding="utf-8"))
    record.update(cycle_timestamp="2026-11-04T15:05:02+05:30", candle_start="2026-11-04T15:00:00+05:30",
                  futures=24000.0)
    (folder / FILE_NAME).write_text(json.dumps(record) + "\n", encoding="utf-8")
    (tmp_path / "research" / "orderflow").mkdir(parents=True)
    (tmp_path / "research" / "orderflow" / "2026-11-04.csv").write_text(
        "time,close\n15:00,24000\n15:05,24001\n15:10,24002\n15:15,24003\n15:20,24004\n15:25,24005\n",
        encoding="utf-8")
    labelled, state = mo.run("2026-11-04", tmp_path, tmp_path / "research")
    item = labelled[0]
    assert item["futures_return_5m"] == 1 and item["futures_return_15m"] is None   # 15:15 bar is past 15:10
    assert item["spot_return_15m"] is None
