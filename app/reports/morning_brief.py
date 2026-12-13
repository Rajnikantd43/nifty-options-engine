"""09:00 morning brief: what the overnight data and the previous session say about today.

REPORT ONLY. It reads stored files (intel collector records, the previous session's
engine records and F3 order-flow ticks); it makes no market-data request, changes no
rule and places nothing. Every number carries its timestamp, and stale or missing
inputs are stated, never filled.

The "lean" is a transparent tally of simple directional cues. It is UNTESTED: each
morning's lean is written once to an append-only cohort ledger, and its usefulness is
judged only by the registered 30-session evaluation; until then the brief shows counts.
"""

import csv
import io
import json
import math
import os
import statistics
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

from app.utils.time_utils import IST

NIFTY = "NSE_INDEX|Nifty 50"
GIFT = "GLOBAL_INDEX|SGX NIFTY"
GLOBALS = (("GLOBAL_INDEX|^GSPC", "S&P 500"), ("GLOBAL_INDEX|^DJI", "Dow Jones"),
           ("GLOBAL_INDEX|IXIX", "US Tech 100 (Nasdaq-100 proxy)"),
           ("GLOBAL_INDEX|DOW FUTURES", "Dow futures (US 30)"),
           ("GLOBAL_INDEX|^N225", "Nikkei 225"), ("GLOBAL_INDEX|^HSI", "Hang Seng"))
US_CASH = ("GLOBAL_INDEX|^GSPC", "GLOBAL_INDEX|^DJI", "GLOBAL_INDEX|IXIX")
ASIA = ("GLOBAL_INDEX|^N225", "GLOBAL_INDEX|^HSI")
FUT_TICKS = Path(r"C:\NiftyData\ticks")
# Research history store (research/download_history.py): complete official 5m bars.
HISTORY_INDEX = Path(os.environ.get("HISTORY_DIR", r"C:\NiftyData\history")) / "index"
GAP_THRESHOLD_PCT = 0.25          # a GIFT move smaller than this is called FLAT
# OV1/OV2 (docs/STRATEGY_LAB.md, 2026-11-05): this implied-open method replayed on Upstox 1-minute
# GIFT history (close + GIFT 15:30 -> 09:00 change vs the actual open). Days before the lean-v2
# cohort only, so the registered evaluation stays blind. A fixed historical figure, not live scoring.
GAP_ESTIMATE_HISTORY = ("226 sessions, 3 Nov 2025 - 20 Oct 2026: median miss 34 pts, 9 in 10 within 83 pts; "
                        "direction right on 109 of 112 gaps of 0.25% or more")
LIVE_MAX_AGE_SECONDS = 1800       # older last trade at brief time = last-session price
NEWS_VOTE_THRESHOLD = 0.25        # weighted news score needed for a news vote
MIN_NEWS_WEIGHT = 8.0             # e.g. about three HIGH market-wide stories; less is too thin to vote
GLOBAL_STALE_HOURS = 80           # Fri US close -> Mon 09:00 IST is ~56 h; older = no vote
# lean-v2 (owner decision 2026-10-20): cues whose pre-registered studies FAILED no longer
# vote; their raw observations stay in sections 4 and 5 with this research status.
# lean-v2.1 (CM02, frozen 2026-10-21 00:30 IST before any cohort row): v2 plus consumer-side
# quote validation (no future/inconsistent quote times) and "Asia now" requires a LIVE quote.
LEAN_VERSION = "lean-v2.1-2026-10-21"
NON_VOTING = {
    "option_writing": ("Option writing (put vs call OI added)",
                       "REJECTED: DW1 writer-flow failed in-sample (2026-10-12, EOD -2.3 pts, n=131); "
                       "forward observation continues in research.forward_dw"),
    "futures_quadrant": ("Futures price/OI build-up",
                         "REJECTED: DW4 futures OI regime failed in-sample (2026-10-12, -1.9 pts); "
                         "F2 oi_buildup / oi_unwind below cost"),
}
# Operational source states (shown apart from the lean; never a vote).
OK, STALE, UNAVAILABLE, AUTH_REQUIRED, SOURCES_DOWN = "OK", "STALE", "UNAVAILABLE", "AUTH_REQUIRED", "SOURCES_DOWN"
COLLECTOR_FRESH_SECONDS = 300
# source -> (provider, seconds without a successful poll before STALE; None = event-driven)
BRIEF_SOURCES = {"global_indices": ("Upstox", 1800), "mcx_crude": ("Upstox", 1800),
                 "news_upstox": ("Upstox", 3600), "institutional_flows": ("Upstox", 6 * 3600 + 1800),
                 "public_news_feeds": ("Public RSS", 1800), "market_news": ("OpenAI", None)}


# ------------------------------------------------------------------ readers
def _csv(path):
    if not Path(path).exists():
        return []
    csv.field_size_limit(10**9)
    with open(path, newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def _num(value):
    try:
        out = float(value)
        return out if math.isfinite(out) else None
    except (TypeError, ValueError):
        return None


def _dt(value):
    try:
        out = datetime.fromisoformat(value)
        return out if out.tzinfo else None
    except (TypeError, ValueError):
        return None


def intel_records(intel_dir, source, since, until):
    """Records of `source` whose available_at lies in [since, until]."""
    out = []
    day = since.date()
    while day <= until.date():
        path = Path(intel_dir) / source / f"{day.isoformat()}.jsonl"
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                at = _dt(record.get("available_at"))
                if at is not None and since <= at <= until:
                    out.append(record)
        day += timedelta(days=1)
    return out


def previous_session(data_dir, today):
    """Latest data/<day> before today that recorded NIFTY bars for that day."""
    for folder in sorted((p for p in Path(data_dir).iterdir() if p.is_dir()), reverse=True):
        try:
            day = date.fromisoformat(folder.name)
        except ValueError:
            continue
        if day >= today:
            continue
        bars = [r for r in _csv(folder / "candles_5m.csv")
                if r.get("instrument_key") == NIFTY and r["timestamp"].startswith(folder.name)]
        if len(bars) >= 60 or (bars and len(_history_rows(folder.name)) >= 70):
            return day, folder
    return None, None


# ------------------------------------------------------------------ sections
def _history_rows(day):
    """Regular-session NIFTY 5m bars for `day` from the research history store."""
    rows = [r for r in _csv(HISTORY_INDEX / f"NIFTY_5m_{day[:7]}.csv")
            if r["timestamp"].startswith(day) and "09:15" <= r["timestamp"][11:16] <= "15:25"]
    return sorted(rows, key=lambda r: r["timestamp"])


def session_rows(folder):
    """{day: rows} of regular-session NIFTY 5m bars, and {day: source}.

    The engine's live file is used when it reaches the 15:25 close bar. A live day that
    stops early (16 Oct: the laptop slept at 14:44, so its last bar was 14:40 and the
    close read 50 pts low) is replaced by the downloaded history bars when those are
    complete; otherwise it stays, marked LIVE_INCOMPLETE. Never mixed bar by bar."""
    by_day = defaultdict(list)
    for r in _csv(Path(folder) / "candles_5m.csv"):
        if r.get("instrument_key") != NIFTY:
            continue
        clock = r["timestamp"][11:16]
        if "09:15" <= clock <= "15:25":
            by_day[r["timestamp"][:10]].append(r)
    sources = {}
    for day, rows in by_day.items():
        if any(r["timestamp"][11:16] == "15:25" for r in rows):
            sources[day] = "LIVE"
            continue
        history = _history_rows(day)
        if len(history) >= 70 and history[-1]["timestamp"][11:16] == "15:25":
            by_day[day], sources[day] = history, "HISTORY_STORE"
        else:
            sources[day] = "LIVE_INCOMPLETE"
    return by_day, sources


def daily_bars(folder):
    """{day: (o, h, l, c)} from the 5m file (it carries ~14 sessions of history)."""
    by_day, _ = session_rows(folder)
    out = {}
    for day, rows in by_day.items():
        rows.sort(key=lambda r: r["timestamp"])
        if len(rows) < 60:
            continue
        out[day] = (_num(rows[0]["open"]), max(_num(r["high"]) for r in rows),
                    min(_num(r["low"]) for r in rows), _num(rows[-1]["close"]))
    return dict(sorted(out.items()))


def candle_pattern(o, h, l, c, prev=None):
    """Deterministic label for one daily candle. Descriptive, not predictive."""
    rng = h - l
    if rng <= 0:
        return "NO_RANGE"
    body, upper, lower = abs(c - o), h - max(o, c), min(o, c) - l
    labels = []
    if body <= 0.1 * rng:
        labels.append("DOJI")
    elif body >= 0.8 * rng:
        labels.append("BULL_MARUBOZU" if c > o else "BEAR_MARUBOZU")
    elif lower >= 2 * body and upper <= body:
        labels.append("HAMMER_SHAPE")
    elif upper >= 2 * body and lower <= body:
        labels.append("SHOOTING_STAR_SHAPE")
    else:
        labels.append("BULL_BODY" if c > o else "BEAR_BODY")
    if prev:
        ph, pl = prev[1], prev[2]
        if h <= ph and l >= pl:
            labels.append("INSIDE_DAY")
        elif h > ph and l < pl:
            labels.append("OUTSIDE_DAY")
    return "+".join(labels)


def session_section(folder, day):
    bars = daily_bars(folder)
    key = day.isoformat()
    if key not in bars:
        return {"status": "MISSING"}
    days = list(bars)
    i = days.index(key)
    o, h, l, c = bars[key]
    prev = bars[days[i - 1]] if i else None
    closes = [bars[d][3] for d in days[max(0, i - 4):i + 1]]
    ranges = [bars[d][1] - bars[d][2] for d in days[max(0, i - 6):i + 1]]
    pivot = (h + l + c) / 3
    snaps = [r for r in _csv(Path(folder) / "market_snapshots.csv")
             if r["timestamp"].startswith(key) and r["timestamp"][11:16] <= "15:30" and _num(r.get("vix"))]
    last = snaps[-1] if snaps else {}
    rows_by_day, sources = session_rows(folder)
    at = {r["timestamp"][11:16]: r for r in rows_by_day.get(key, [])}
    last_hour = (_num(at["15:25"]["close"]) - _num(at["14:30"]["open"])) if "15:25" in at and "14:30" in at else None
    return {
        "status": "OK", "day": key, "open": o, "high": h, "low": l, "close": c,
        "bars_source": sources.get(key, "LIVE"),
        "change": c - prev[3] if prev else None,
        "change_pct": (c / prev[3] - 1) * 100 if prev else None,
        "gap": o - prev[3] if prev else None,
        "close_location": (c - l) / (h - l) if h > l else None,
        "pattern": candle_pattern(o, h, l, c, prev),
        "narrowest_of_7": len(ranges) >= 7 and ranges[-1] == min(ranges),
        "last5_closes": closes, "trend5": closes[-1] - closes[0] if len(closes) >= 2 else None,
        "last_hour": last_hour,
        "levels": {"PDH": h, "PDL": l, "PDC": c, "pivot": pivot, "R1": 2 * pivot - l, "S1": 2 * pivot - h,
                   "prev_OR_high": _num(last.get("opening_range_high")),
                   "prev_OR_low": _num(last.get("opening_range_low"))},
        "vix": _num(last.get("vix")), "vix_change_pct": _num(last.get("vix_change_percent")),
        "regime_at_close": last.get("regime"),
    }


def options_section(folder, day):
    # Market-hours rows only: on 16 Oct a 17:45 post-resume row carried a stale chain.
    rows = [r for r in _csv(Path(folder) / "decision_inputs.csv")
            if r["timestamp"].startswith(day.isoformat()) and r["timestamp"][11:16] <= "15:30"]
    if not rows:
        return {"status": "MISSING"}
    data = json.loads(rows[-1]["input_json"])
    inputs = data.get("inputs", data)
    chain = inputs.get("option_chain") or {}
    spot = _num(inputs.get("spot"))
    strikes, call_add, put_add = [], [], []
    call_total = put_total = 0.0
    for s in chain.get("strikes", []):
        k = _num(s.get("strike"))
        ce, pe = s.get("call") or {}, s.get("put") or {}
        coi, poi = _num(ce.get("open_interest")), _num(pe.get("open_interest"))
        cprev, pprev = _num(ce.get("previous_open_interest")), _num(pe.get("previous_open_interest"))
        if coi is not None:
            call_total += coi
        if poi is not None:
            put_total += poi
        if k is None or spot is None or abs(k - spot) > 600:
            continue
        strikes.append((k, coi, poi))
        if coi is not None and cprev is not None:
            call_add.append((coi - cprev, k))
        if poi is not None and pprev is not None:
            put_add.append((poi - pprev, k))
    atm = min(chain.get("strikes", []), key=lambda s: abs(_num(s.get("strike")) - spot), default=None) if spot else None
    iv = None
    straddle = None
    if atm:
        ivs = [_num((atm.get(side) or {}).get("implied_volatility")) for side in ("call", "put")]
        ivs = [v for v in ivs if v]
        iv = statistics.fmean(ivs) if ivs else None
        legs = [_num((atm.get(side) or {}).get("last_price")) for side in ("call", "put")]
        straddle = sum(legs) if all(legs) else None
    near = [s for s in strikes if s[1] is not None and s[2] is not None]
    return {
        "status": "OK", "as_of": rows[-1]["timestamp"], "expiry": chain.get("expiry"), "spot": spot,
        "pcr": put_total / call_total if call_total else None,
        "max_call_oi_strike": max(near, key=lambda s: s[1])[0] if near else None,
        "max_put_oi_strike": max(near, key=lambda s: s[2])[0] if near else None,
        "top_call_writing": sorted(call_add, reverse=True)[:3],
        "top_put_writing": sorted(put_add, reverse=True)[:3],
        "net_call_oi_change": sum(x for x, _ in call_add), "net_put_oi_change": sum(x for x, _ in put_add),
        "atm_iv": iv, "atm_straddle": straddle,
        "implied_day_move": spot * iv / 100 / math.sqrt(252) if spot and iv else None,
    }


def futures_section(day, ticks_dir=FUT_TICKS):
    files = sorted((Path(ticks_dir) / day.isoformat()).glob("NSE_FO_*.jsonl")) if ticks_dir else []
    if not files:
        return {"status": "MISSING"}
    first = last = None
    hour = []
    with open(files[0], encoding="utf-8") as handle:
        for line in handle:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            clock = r.get("recv", "")[11:16]
            if not ("09:15" <= clock < "15:30") or r.get("ltp") is None or r.get("oi") is None:
                continue
            first = first or r
            last = r
            if clock >= "14:30":
                hour.append(r)
    if not first:
        return {"status": "MISSING"}
    dp, doi = last["ltp"] - first["ltp"], last["oi"] - first["oi"]
    quadrant = ("LONG_BUILDUP" if dp > 0 and doi > 0 else "SHORT_COVERING" if dp > 0 else
                "SHORT_BUILDUP" if doi > 0 else "LONG_UNWINDING")
    return {"status": "OK", "file": files[0].name, "price_change": dp, "oi_change": doi,
            "oi_change_pct": doi / first["oi"] * 100 if first["oi"] else None, "quadrant": quadrant,
            "close": last["ltp"],
            "last_hour_oi_change": (hour[-1]["oi"] - hour[0]["oi"]) if len(hour) > 1 else None,
            "last_hour_price_change": (hour[-1]["ltp"] - hour[0]["ltp"]) if len(hour) > 1 else None}


RECEIPT_SKEW_SECONDS = 120        # provider trade time may lead our receipt clock by this much


def _valid_quote(record, now):
    """Consumer-side check (CM02): a finite positive price whose provider trade time is
    not after brief time and not (beyond clock skew) after our own receipt."""
    p = record.get("payload") or {}
    traded, received = _dt(p.get("last_trade_time")), _dt(record.get("available_at"))
    last = _num(p.get("last_price"))
    if traded is None or received is None or last is None or last <= 0:
        return False
    if p.get("net_change") is not None and _num(p.get("net_change")) is None:
        return False
    return traded <= now and (traded - received).total_seconds() <= RECEIPT_SKEW_SECONDS


def _latest(records, key, now):
    rows = [r for r in records if (r.get("payload") or {}).get("instrument_key") == key
            and r.get("status") in ("OK", "STALE")]
    return max(rows, key=lambda r: r["available_at"]) if rows else None


def _near(records, key, target, tolerance=timedelta(minutes=25), now=None):
    best = None
    for r in records:
        p = r.get("payload") or {}
        traded = _dt(p.get("last_trade_time"))
        if p.get("instrument_key") != key or traded is None or r.get("status") != "OK":
            continue
        if now is not None and not _valid_quote(r, now):
            continue
        gap = abs(traded - target)
        if gap <= tolerance and (best is None or gap < best[0]):
            best = (gap, r)
    return best[1] if best else None


def global_section(intel_dir, prev_close_at, now):
    records = intel_records(intel_dir, "global_indices", prev_close_at - timedelta(hours=2), now)
    rows = []
    for key, label in ((GIFT, "GIFT Nifty"),) + GLOBALS:
        rec = _latest(records, key, now)
        if rec is None:
            rows.append({"key": key, "label": label, "status": "NO_DATA"})
            continue
        p = rec["payload"]
        traded = _dt(p.get("last_trade_time"))
        # CM08: Nikkei / Hang Seng cash sessions end by ~13:40 IST on weekdays; a weekend
        # provider trade time (HSI showed Sat 17 Oct 08:40) cannot be a real trade.
        weekend_asia = key in ASIA and traded is not None and traded.astimezone(IST).weekday() >= 5
        if weekend_asia or not _valid_quote(rec, now):
            # Future/weekend/inconsistent provider time or a non-finite price: shown, never used.
            rows.append({"key": key, "label": label, "status": "INVALID",
                         "last_trade_time": p.get("last_trade_time"), "traded_today": False})
            continue
        last, change = _num(p.get("last_price")), _num(p.get("net_change"))
        base = (last - change) if last is not None and change is not None else None
        age = (now - traded).total_seconds()
        # Freshness is judged at brief time, not at collection time: a quote that was
        # live yesterday afternoon is a last-session price this morning.
        fresh = rec["status"] == "OK" and 0 <= age <= LIVE_MAX_AGE_SECONDS
        old = age > GLOBAL_STALE_HOURS * 3600
        rows.append({"key": key, "label": label, "status": "LIVE" if fresh else STALE if old else "LAST_SESSION",
                     "last": last,
                     "change_pct": (change / base * 100) if base else None,
                     "last_trade_time": p.get("last_trade_time"),
                     "traded_today": traded is not None and traded.astimezone(IST).date() == now.astimezone(IST).date()})
    since_close, states = {}, {}
    for key in (GIFT, "GLOBAL_INDEX|DOW FUTURES"):
        then, current = _near(records, key, prev_close_at, now=now), _latest(records, key, now)
        traded = _dt((current or {}).get("payload", {}).get("last_trade_time")) if current else None
        # 19 Oct: the current GIFT quote was fine but no quote existed near 16 Oct's close
        # (laptop asleep from 14:44), and the brief called the gap FLAT "by default".
        if current is None:
            states[key] = {"state": "NO_DATA", "why": "no stored quote"}
        elif not _valid_quote(current, now):
            states[key] = {"state": "INVALID", "why": f"quote time {str(traded)[:16]} after brief/receipt time "
                                                      "or non-finite price"}
        elif current["status"] != "OK" or not 0 <= (now - traded).total_seconds() <= LIVE_MAX_AGE_SECONDS:
            states[key] = {"state": STALE, "why": f"latest quote traded {str(traded)[:16] if traded else 'unknown'}"}
        elif not then or not then["payload"]["last_price"]:
            states[key] = {"state": "BASE_MISSING",
                           "why": f"no quote within 25 min of the previous close ({prev_close_at:%d %b %H:%M})"}
        else:
            states[key] = {"state": OK, "why": None}
        if states[key]["state"] == OK:
            a, b = then["payload"]["last_price"], current["payload"]["last_price"]
            since_close[key] = {"from": a, "to": b, "change": b - a, "change_pct": (b / a - 1) * 100,
                                "from_time": then["payload"]["last_trade_time"],
                                "to_time": current["payload"]["last_trade_time"]}
    crude = intel_records(intel_dir, "mcx_crude", prev_close_at - timedelta(hours=2), now)
    crude = [r for r in crude if (r.get("payload") or {}).get("last_price") and r.get("status") in ("OK", "STALE")]
    crude_row = None
    if crude:
        p = max(crude, key=lambda r: r["available_at"])["payload"]
        base = p["last_price"] - (p.get("net_change") or 0)
        crude_row = {"last": p["last_price"], "change_pct": (p.get("net_change") or 0) / base * 100 if base else None,
                     "contract": (p.get("contract") or {}).get("trading_symbol"), "time": p.get("last_trade_time")}
    return {"rows": rows, "since_nifty_close": since_close, "since_close_state": states, "crude": crude_row}


def source_health(intel_dir, now):
    """Collector-reported state of each source the brief reads, at brief time.

    Operational only: it never enters the lean. AUTH_REQUIRED = the provider rejected
    the token (renew it); SOURCES_DOWN = the collector itself is not running."""
    try:
        status = json.loads((Path(intel_dir) / "collector_status.json").read_text(encoding="utf-8"))
        updated = _dt(status.get("updated_at"))
        running = (status.get("state") == "RUNNING" and updated is not None
                   and -RECEIPT_SKEW_SECONDS <= (now - updated).total_seconds() <= COLLECTOR_FRESH_SECONDS)
    except (OSError, ValueError):
        status, running = {}, False
    out = {}
    for name, (provider, max_age) in BRIEF_SOURCES.items():
        info = (status.get("sources") or {}).get(name) or {}
        at = _dt(info.get("at"))
        if not running:
            state, why = SOURCES_DOWN, "collector not running" if status else "no collector status"
        elif info.get("reason") == "HTTP_401_TOKEN":
            state, why = AUTH_REQUIRED, f"{provider} rejected the access token"
        elif info.get("state") in ("UNAVAILABLE", "DISABLED_SCHEMA", "BUDGET"):
            state, why = UNAVAILABLE, str(info.get("reason") or info.get("state"))
        elif at is None:
            state, why = UNAVAILABLE, "never polled by this collector run"
        elif (now - at).total_seconds() < -RECEIPT_SKEW_SECONDS:
            state, why = UNAVAILABLE, f"last poll time {at:%H:%M} is in the future"
        elif max_age is not None and (now - at).total_seconds() > max_age:
            state, why = STALE, f"last poll {at:%H:%M}"
        else:
            state, why = OK, None
        out[name] = {"provider": provider, "state": state, "why": why, "last_poll": info.get("at")}
    states = {v["state"] for v in out.values()}
    overall = (SOURCES_DOWN if SOURCES_DOWN in states else AUTH_REQUIRED if AUTH_REQUIRED in states
               else UNAVAILABLE if UNAVAILABLE in states else STALE if STALE in states else OK)
    return {"overall": overall, "sources": out, "read_at": now.isoformat(timespec="seconds")}


IMPORTANCE_WEIGHT = {"HIGH": 3.0, "MEDIUM": 2.0, "LOW": 1.0}
SCOPE_WEIGHT = {"MARKET_WIDE": 1.0, "INDEX_HEAVYWEIGHT": 0.7, "SECTOR": 0.5}
IMPACT_SIGN = {"POSITIVE": 1, "NEGATIVE": -1, "NEUTRAL": 0, "UNCLEAR": 0}
NEWS_STALE_BEFORE = timedelta(hours=6)     # stories published this long before the close are old news


def news_section(intel_dir, since, now, limit=8):
    """Index-relevant overnight news from `market_news` labels (UNVALIDATED LLM labels).

    Window: labels available by `now` for stories published after `since` minus 6 hours
    (undated stories count if first labelled after `since`). One entry per event_key
    (highest weight kept), so a story repeated by several feeds counts once.
    score = sum(sign x weight) / sum(weight) over index-relevant events, in [-1, +1].
    """
    labels = [r for r in intel_records(intel_dir, "market_news", since - timedelta(hours=12), now)
              if r.get("status") == "OK"]
    events = {}
    for r in labels:
        p = r.get("payload") or {}
        published = _dt(p.get("published_at"))
        if published is not None and published < since - NEWS_STALE_BEFORE:
            continue
        if published is None and _dt(r.get("available_at")) < since:
            continue
        if p.get("scope") not in SCOPE_WEIGHT:
            continue
        weight = IMPORTANCE_WEIGHT.get(p.get("importance"), 1.0) * SCOPE_WEIGHT[p["scope"]]
        key = p.get("event_key") or p.get("headline")
        if key not in events or weight > events[key]["weight"]:
            events[key] = {"weight": weight, "sign": IMPACT_SIGN.get(p.get("nifty_impact"), 0),
                           "impact": p.get("nifty_impact"), "theme": p.get("theme"), "scope": p.get("scope"),
                           "importance": p.get("importance"), "headline": p.get("headline") or "",
                           "publisher": p.get("publisher") or "", "published_at": p.get("published_at")}
    rows = sorted(events.values(), key=lambda e: e["weight"], reverse=True)
    total = sum(e["weight"] for e in rows)
    score = sum(e["sign"] * e["weight"] for e in rows) / total if total else None
    themes = defaultdict(lambda: [0, 0, 0])            # positive, negative, other
    for e in rows:
        themes[e["theme"]][0 if e["sign"] > 0 else 1 if e["sign"] < 0 else 2] += 1
    return {"labelled": len(labels), "events": len(rows), "weight": total, "score": score,
            "themes": {k: v for k, v in sorted(themes.items(), key=lambda kv: -sum(kv[1]))},
            "top": rows[:limit]}


def institutional_section(intel_dir, prev_day, now, history_days=5):
    """FII/DII activity for the previous session (CONTEXT ONLY: the pre-registered
    next-day study FD1-FD4 found no predictive value, so this never votes).

    The previous session's row counts only if it was available by `now`; older
    sessions (for the 5-day context) may be BACKFILL rows."""
    folder = Path(intel_dir) / "institutional_flows"
    by_day = defaultdict(dict)
    for path in sorted(folder.glob("*.jsonl")) if folder.exists() else []:
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            p = r.get("payload") or {}
            day = p.get("session_date")
            if not day or day > prev_day.isoformat():
                continue
            if day == prev_day.isoformat():
                at = _dt(r.get("available_at"))
                if at is None or at > now:
                    continue
            by_day[day][(p.get("kind"), p.get("segment"))] = p
    days = sorted(by_day)
    if prev_day.isoformat() not in by_day:
        return {"status": "NOT_AVAILABLE", "day": prev_day.isoformat()}
    cur = by_day[prev_day.isoformat()]
    prior = by_day[days[-2]] if len(days) >= 2 else {}

    def net(x, kind):
        p = x.get((kind, "NSE_EQ|CASH"))
        return p.get("net_amount") if p else None

    def fut(x):
        p = x.get(("FII", "NSE_FO|INDEX_FUTURES"))
        if not p:
            return None
        long_, short = p.get("total_long_contracts") or 0, p.get("total_short_contracts") or 0
        return {"long": long_, "short": short, "long_share": long_ / (long_ + short) if long_ + short else None}

    def opt(x):
        p = x.get(("FII", "NSE_FO|INDEX_OPTIONS"))
        if not p:
            return None
        return {k: p.get(f"total_{k}_contracts") or 0 for k in ("call_long", "call_short", "put_long", "put_short")}

    recent = days[-history_days:]
    f_now, f_prev = fut(cur), fut(prior)
    return {"status": "OK", "day": prev_day.isoformat(),
            "fii_cash_net": net(cur, "FII"), "dii_cash_net": net(cur, "DII"),
            "fii_cash_5d": sum(net(by_day[d], "FII") or 0 for d in recent),
            "dii_cash_5d": sum(net(by_day[d], "DII") or 0 for d in recent), "days_5d": len(recent),
            "fii_index_futures": f_now,
            "fii_long_share_change": (f_now["long_share"] - f_prev["long_share"])
            if f_now and f_prev and f_now["long_share"] is not None and f_prev["long_share"] is not None else None,
            "fii_index_options": opt(cur)}


def calendar_section(intel_dir, today, now):
    out = []
    for r in intel_records(intel_dir, "calendar", now - timedelta(days=3), now):
        p = r.get("payload") or {}
        if p.get("scheduled_date") == today.isoformat():
            out.append((p.get("scheduled_time") or "", p.get("title"), p.get("status")))
    return sorted(set(out))


# ------------------------------------------------------------------ lean + ledger
def lean(session, options, futures, globals_, news):
    """Directional cues as votes (+1 up, -1 down, 0 none). Transparent and UNTESTED.

    lean-v2: missing or stale inputs cast no vote and produce no gap call
    (gap_call UNAVAILABLE); research-rejected cues are listed under `info`, never voted."""
    votes, info = [], []

    def vote(name, value, why):
        votes.append({"cue": name, "vote": value, "why": why})

    gift = globals_["since_nifty_close"].get(GIFT)
    if gift:
        v = 1 if gift["change_pct"] > GAP_THRESHOLD_PCT else -1 if gift["change_pct"] < -GAP_THRESHOLD_PCT else 0
        vote("GIFT Nifty since NIFTY close", v, f"{gift['change']:+.0f} pts ({gift['change_pct']:+.2f}%)")
    us = [r["change_pct"] for r in globals_["rows"] if r["key"] in US_CASH and r.get("change_pct") is not None
          and r["status"] != STALE]
    if us:
        m = statistics.fmean(us)
        vote("US cash indices (last session)", 1 if m > 0.3 else -1 if m < -0.3 else 0, f"avg {m:+.2f}%")
    dow = globals_["since_nifty_close"].get("GLOBAL_INDEX|DOW FUTURES")
    if dow:
        vote("Dow futures since NIFTY close", 1 if dow["change_pct"] > 0.2 else -1 if dow["change_pct"] < -0.2 else 0,
             f"{dow['change_pct']:+.2f}%")
    # "Asia now" means a LIVE quote (CM02): a same-day quote that stopped updating is stale.
    asia = [r["change_pct"] for r in globals_["rows"] if r["key"] in ASIA and r.get("change_pct") is not None
            and r.get("traded_today") and r.get("status") == "LIVE"]
    if asia:
        m = statistics.fmean(asia)
        vote("Asia now (Nikkei/Hang Seng)", 1 if m > 0.3 else -1 if m < -0.3 else 0, f"avg {m:+.2f}%")
    if session.get("status") == "OK" and session.get("close_location") is not None:
        cl = session["close_location"]
        vote("Previous close location in range", 1 if cl >= 0.75 else -1 if cl <= 0.25 else 0, f"{cl:.0%} of range")
    if futures.get("status") == "OK":
        name, status = NON_VOTING["futures_quadrant"]
        info.append({"cue": name, "observation": futures["quadrant"], "research_status": status})
    if options.get("status") == "OK":
        dc, dp = options["net_call_oi_change"], options["net_put_oi_change"]
        total = abs(dc) + abs(dp)
        if total:
            name, status = NON_VOTING["option_writing"]
            info.append({"cue": name, "observation": f"ratio {(dp - dc) / total:+.2f}", "research_status": status})
    if news.get("score") is not None and news.get("weight", 0) >= MIN_NEWS_WEIGHT:
        sc = news["score"]
        vote("Overnight index-relevant news (LLM labels, unvalidated)",
             1 if sc >= NEWS_VOTE_THRESHOLD else -1 if sc <= -NEWS_VOTE_THRESHOLD else 0,
             f"score {sc:+.2f} over {news['events']} distinct stories")
    total = sum(v["vote"] for v in votes)
    active = sum(1 for v in votes if v["vote"])
    label = "UP" if total >= 2 else "DOWN" if total <= -2 else "MIXED"
    gap_state = (globals_.get("since_close_state") or {}).get(GIFT, {"state": OK if gift else "NO_DATA"})["state"]
    gap = "UNAVAILABLE"                     # never FLAT by default from a missing GIFT input
    if gift and session.get("status") == "OK":
        gap = "UP" if gift["change_pct"] > GAP_THRESHOLD_PCT else "DOWN" if gift["change_pct"] < -GAP_THRESHOLD_PCT else "FLAT"
    return {"votes": votes, "info": info, "score": total, "active": active, "lean": label, "gap_call": gap,
            "gap_state": gap_state, "lean_version": LEAN_VERSION,
            "implied_open": (session["close"] + gift["change"]) if gift and session.get("status") == "OK" else None}


# Registered cohort ledger (CM06, 2026-10-21). One write-once row per day holding every
# admission input of the 30-session evaluation and NO outcome: outcomes are bound only by
# the registered evaluation after its release. The lean-v1 ledger (ledger.csv, 14-20 Oct,
# exposed) is frozen as it is and never written again.
LEDGER_FIELDS = ["day", "generated_at", "recorded_at", "lean_version", "prev_close", "implied_open",
                 "gap_call", "gap_state", "lean", "score", "active", "news_score", "news_events",
                 "news_weight", "sources_state", "record_hash"]
COHORT_LEDGER = "ledger_lean_v2.csv"
GAP_CALLS = ("UP", "DOWN", "FLAT")
EVALUATION_SESSIONS = 30
COHORT_CUTOFF = "09:15:00"         # generated_at and recorded_at strictly before 09:15:00.000 IST


def ledger_rows(path):
    return _csv(path)


def _cell(value):
    return "" if value is None else value


def record_lean(path, today, now, session, result, news=None, health=None):
    """Append today's cohort row once. Never rewrites the file; refuses a legacy ledger."""
    from app.utils.evidence_guard import EvidenceCollision, sha256_bytes, write_once
    path = Path(path)
    header = (",".join(LEDGER_FIELDS) + "\r\n").encode("utf-8")
    if path.exists():
        with open(path, newline="", encoding="utf-8") as handle:
            if next(csv.reader(handle), None) != LEDGER_FIELDS:
                return False                 # a different (e.g. lean-v1) ledger is never modified
    else:
        write_once(path, header)
    try:
        if not write_once(path.with_name(path.name + ".days") / today.isoformat(), b"recorded"):
            return False
    except EvidenceCollision:
        return False
    news = news or {}
    row = {"day": today.isoformat(), "generated_at": now.isoformat(),
           "recorded_at": datetime.now(IST).isoformat(), "lean_version": result.get("lean_version", ""),
           "prev_close": session.get("close"), "implied_open": result.get("implied_open"),
           "gap_call": result["gap_call"], "gap_state": result.get("gap_state", ""), "lean": result["lean"],
           "score": result["score"], "active": result.get("active", ""),
           # Kept separately so news can later be tested on its own and against price cues.
           "news_score": round(news["score"], 3) if news.get("score") is not None else "",
           "news_events": news.get("events", ""), "news_weight": news.get("weight", ""),
           "sources_state": (health or {}).get("overall", "")}
    row = {k: _cell(v) for k, v in row.items()}
    row["record_hash"] = sha256_bytes(json.dumps(row, sort_keys=True, default=str).encode("utf-8"))
    buffer = io.StringIO(newline="")
    csv.DictWriter(buffer, fieldnames=LEDGER_FIELDS).writerow(row)
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | getattr(os, "O_BINARY", 0))
    try:
        os.write(fd, buffer.getvalue().encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    return True


def score_ledger(path, data_dir, now):
    """Retired 2026-10-21 (CM06). Writing outcomes into the forecast ledger exposed interim
    results and rewrote the file; outcomes are bound only by the registered evaluation."""
    return 0


def track_record(path):
    """Counts only (CM06/P3): no hit or accuracy figure before the registered evaluation."""
    rows = ledger_rows(path)
    cohort = [r for r in rows if r.get("lean_version") == LEAN_VERSION]
    return {"recorded": len(cohort), "required": EVALUATION_SESSIONS, "blind": True}


# ------------------------------------------------------------------ build + render
def build(data_dir, intel_dir, today, now, ledger_path, ticks_dir=FUT_TICKS):
    prev_day, folder = previous_session(data_dir, today)
    if prev_day is None:
        return {"status": "NO_PREVIOUS_SESSION", "today": today.isoformat(), "generated_at": now.isoformat()}
    prev_close_at = datetime.combine(prev_day, datetime.min.time(), IST).replace(hour=15, minute=30)
    session = session_section(folder, prev_day)
    options = options_section(folder, prev_day)
    futures = futures_section(prev_day, ticks_dir)
    globals_ = global_section(intel_dir, prev_close_at, now)
    news = news_section(intel_dir, prev_close_at, now)
    health = source_health(intel_dir, now)
    result = lean(session, options, futures, globals_, news)
    provider = health["sources"]["global_indices"]["state"]
    if result["gap_state"] in ("NO_DATA", STALE) and provider in (AUTH_REQUIRED, SOURCES_DOWN):
        result["gap_state"] = provider          # say why GIFT is missing, not just that it is
    return {"status": "OK", "today": today.isoformat(), "generated_at": now.isoformat(timespec="seconds"),
            "previous_day": prev_day.isoformat(), "session": session, "options": options, "futures": futures,
            "globals": globals_, "news": news, "health": health, "calendar": calendar_section(intel_dir, today, now),
            "institutional": institutional_section(intel_dir, prev_day, now),
            "lean": result, "track_record": track_record(ledger_path)}


def _f(value, fmt="{:,.1f}", missing="n/a"):
    return fmt.format(value) if isinstance(value, (int, float)) else missing


def render(brief):
    if brief["status"] != "OK":
        return f"NIFTY morning brief {brief['today']}", f"No previous session data found ({brief['status']})."
    s, o, fu, g, n, le = (brief[k] for k in ("session", "options", "futures", "globals", "news", "lean"))
    lines = [f"NIFTY MORNING BRIEF - {brief['today']} (generated {brief['generated_at'][11:16]} IST)",
             "Report only. Not a trade instruction. The lean below is UNTESTED; see the track record.", ""]
    health = brief.get("health") or {"overall": "UNKNOWN", "sources": {}}
    lines.append(f"0. DATA STATUS: {health['overall']} (operational only; never part of the lean)")
    for name, h in health["sources"].items():
        if h["state"] != OK:
            lines.append(f"   {name:20} {h['state']:14} {h['provider']}: {h['why']}")
    if health["overall"] == AUTH_REQUIRED:
        lines.append("   -> Renew the Upstox token (python main.py login); collectors pick it up on their next poll.")
    lines += ["", "1. EXPECTED OPEN"]
    gift = g["since_nifty_close"].get(GIFT)
    if gift and le.get("implied_open"):
        lines.append(f"   GIFT Nifty moved {gift['change']:+.0f} pts ({gift['change_pct']:+.2f}%) since NIFTY's "
                     f"close ({gift['from_time'][11:16]} -> {gift['to_time'][11:16]}).")
        lines.append(f"   Implied NIFTY open ~ {le['implied_open']:,.0f} vs previous close {s['close']:,.1f} -> gap call {le['gap_call']}.")
        lines.append(f"   History of this estimate ({GAP_ESTIMATE_HISTORY}).")
        lines.append("   The open is set overnight (US session, Asia's morning); after 09:15 GIFT only mirrors NIFTY.")
    else:
        why = ((g.get("since_close_state") or {}).get(GIFT) or {}).get("why") or "no matching quotes"
        lines.append(f"   GIFT Nifty change since NIFTY close: UNAVAILABLE ({le.get('gap_state', 'NO_DATA')}: {why}). "
                     "No gap call or implied open is made.")
    lines += ["", "2. OVERNIGHT GLOBAL MARKETS (latest stored quote)"]
    for r in g["rows"]:
        if r["status"] == "NO_DATA":
            lines.append(f"   {r['label']:32} no data collected")
        elif r["status"] == "INVALID":
            lines.append(f"   {r['label']:32} INVALID quote (time {str(r.get('last_trade_time'))[:16]}); not used")
        else:
            live = {"LIVE": "live", STALE: f"STALE >{GLOBAL_STALE_HOURS} h, no vote"}.get(r["status"], "last trade")
            lines.append(f"   {r['label']:32} {_f(r['last'], '{:,.1f}'):>10}  {_f(r.get('change_pct'), '{:+.2f}%'):>8}  "
                         f"({live}, {str(r.get('last_trade_time') or '')[5:16].replace('T', ' ')})")
    dow = g["since_nifty_close"].get("GLOBAL_INDEX|DOW FUTURES")
    if dow:
        lines.append(f"   Dow futures since NIFTY close: {dow['change_pct']:+.2f}%")
    if g.get("crude"):
        c = g["crude"]
        lines.append(f"   MCX crude ({c['contract']}): {c['last']:,.0f}  {_f(c['change_pct'], '{:+.2f}%')}")
    lines += ["", f"3. PREVIOUS SESSION ({brief['previous_day']})"]
    if s.get("status") == "OK":
        lines.append(f"   O {s['open']:,.1f}  H {s['high']:,.1f}  L {s['low']:,.1f}  C {s['close']:,.1f}  "
                     f"change {_f(s['change'], '{:+.1f}')} ({_f(s['change_pct'], '{:+.2f}%')}), opening gap {_f(s['gap'], '{:+.1f}')}")
        lines.append(f"   Candle: {s['pattern']}; closed at {s['close_location']:.0%} of the day's range; "
                     f"last hour {_f(s['last_hour'], '{:+.1f}')} pts{'; narrowest range of 7 days' if s['narrowest_of_7'] else ''}")
        lines.append(f"   Last 5 closes: {', '.join(f'{x:,.0f}' for x in s['last5_closes'])} (net {_f(s['trend5'], '{:+.0f}')})")
        lines.append(f"   India VIX {_f(s['vix'], '{:.2f}')} ({_f(s['vix_change_pct'], '{:+.1f}%')}); regime at close {s['regime_at_close']}")
        if s.get("bars_source") == "HISTORY_STORE":
            lines.append("   NOTE: the engine's live record of this session is incomplete, so the bars above are the "
                         "downloaded official history; VIX and regime are from the engine's last live snapshot.")
        elif s.get("bars_source") == "LIVE_INCOMPLETE":
            lines.append("   WARNING: this session's live record ends before 15:25 and no complete history is "
                         "stored yet; the close above is NOT the official close.")
        lv = s["levels"]
        lines.append(f"   Levels: PDH {lv['PDH']:,.0f} | PDL {lv['PDL']:,.0f} | PDC {lv['PDC']:,.0f} | pivot {lv['pivot']:,.0f} "
                     f"| R1 {lv['R1']:,.0f} | S1 {lv['S1']:,.0f}")
    else:
        lines.append("   Previous session bars missing.")
    lines += ["", "4. OPTIONS POSITIONING (last chain of the previous session"
              + (f", as of {o['as_of'][11:16]})" if o.get("as_of") else ")")]
    if o.get("status") == "OK":
        lines.append(f"   Expiry {o['expiry']}  PCR {_f(o['pcr'], '{:.2f}')}  max call OI {_f(o['max_call_oi_strike'], '{:.0f}')} "
                     f"(resistance)  max put OI {_f(o['max_put_oi_strike'], '{:.0f}')} (support)")
        lines.append("   Heaviest call writing: " + ", ".join(f"{k:.0f} (+{x/1e5:.1f}L)" for x, k in o["top_call_writing"]))
        lines.append("   Heaviest put writing:  " + ", ".join(f"{k:.0f} (+{x/1e5:.1f}L)" for x, k in o["top_put_writing"]))
        lines.append(f"   ATM IV {_f(o['atm_iv'], '{:.1f}%')}, straddle {_f(o['atm_straddle'], '{:.0f}')}; "
                     f"options imply a one-day move of about +/-{_f(o['implied_day_move'], '{:.0f}')} pts")
        lines.append("   Observation only. Option-writing flow as a direction cue: "
                     + NON_VOTING["option_writing"][1] + ".")
    else:
        lines.append("   Option chain missing.")
    lines += ["", "5. FUTURES BUILD-UP (previous session, recorded ticks)"]
    if fu.get("status") == "OK":
        lines.append(f"   Price {fu['price_change']:+.1f}, OI {fu['oi_change']:+,.0f} ({_f(fu['oi_change_pct'], '{:+.2f}%')}) -> {fu['quadrant']}")
        if fu.get("last_hour_oi_change") is not None:
            lines.append(f"   Last hour: price {fu['last_hour_price_change']:+.1f}, OI {fu['last_hour_oi_change']:+,.0f}")
        lines.append("   Observation only: " + NON_VOTING["futures_quadrant"][1] + ".")
    else:
        lines.append("   No recorded futures ticks for the previous session.")
    lines += ["", "6. OVERNIGHT NEWS FOR NIFTY (market-impact LLM labels; unvalidated)"]
    if n["events"]:
        lines.append(f"   {n['events']} distinct index-relevant stories (from {n['labelled']} labels); "
                     f"weighted news score {_f(n['score'], '{:+.2f}')} (-1 all negative .. +1 all positive)")
        lines.append("   By theme (positive/negative/neutral): " + "; ".join(
            f"{theme} {p}/{m}/{o}" for theme, (p, m, o) in list(n["themes"].items())[:6]))
        for e in n["top"]:
            lines.append(f"   [{e['importance']}/{e['impact']}/{e['theme']}] {e['headline'][:120]} ({e['publisher']})")
    else:
        lines.append(f"   No index-relevant stories labelled in the window ({n['labelled']} labels read).")
    inst = brief.get("institutional") or {"status": "NOT_AVAILABLE"}
    lines += ["", f"6b. FII / DII ACTIVITY ({inst.get('day', brief['previous_day'])}; context only, Rs crore)"]
    if inst["status"] == "OK":
        lines.append(f"   Cash: FII net {_f(inst['fii_cash_net'], '{:+,.0f}')} | DII net {_f(inst['dii_cash_net'], '{:+,.0f}')}  "
                     f"(last {inst['days_5d']} sessions: FII {inst['fii_cash_5d']:+,.0f}, DII {inst['dii_cash_5d']:+,.0f})")
        fu = inst.get("fii_index_futures")
        if fu and fu["long_share"] is not None:
            lines.append(f"   FII index futures: {fu['long']:,} long / {fu['short']:,} short = {fu['long_share']:.0%} long"
                         f" ({_f((inst['fii_long_share_change'] or 0) * 100, '{:+.1f}')} pts vs prior session)")
        op = inst.get("fii_index_options")
        if op:
            lines.append(f"   FII index options: calls {op['call_long']:,} long / {op['call_short']:,} short; "
                         f"puts {op['put_long']:,} long / {op['put_short']:,} short")
        lines.append("   Not a vote: pre-registered study FD1-FD4 (Apr-Jul 2026) found no next-day predictive value.")
    else:
        lines.append("   Not yet available (NSE publishes in the evening; the collector polls every 3 hours).")
    if brief["calendar"]:
        lines += ["", "7. SCHEDULED TODAY"] + [f"   {t} {title} ({status})" for t, title, status in brief["calendar"]]
    lines += ["", f"8. LEAN (simple cue tally; UNTESTED; {le.get('lean_version', 'lean-v1')})"]
    for v in le["votes"]:
        lines.append(f"   {'+' if v['vote'] > 0 else '-' if v['vote'] < 0 else '0'} {v['cue']}: {v['why']}")
    lines.append(f"   => score {le['score']:+d} from {le['active']} active cues: LEAN {le['lean']}")
    for i in le.get("info", []):
        lines.append(f"   (not voting) {i['cue']}: {i['observation']} - {i['research_status']}")
    tr = brief["track_record"]
    lines.append(f"   Track record: blind until the registered {tr['required']}-session evaluation "
                 f"({tr['recorded']} cohort session(s) recorded; no outcome is computed before then).")
    lines += ["", "The gap estimate follows GIFT Nifty and is usually close. The day-direction lean has no proven",
              "accuracy yet; a correct lean did not make the engine's trades profitable on 12-13 Oct."]
    flag = f"[{health['overall'].replace('_', ' ')}] " if health["overall"] in (AUTH_REQUIRED, SOURCES_DOWN) else ""
    subject = (f"{flag}NIFTY brief {brief['today']}: gap {le['gap_call']}"
               f"{' ~' + format(le['implied_open'], ',.0f') if le.get('implied_open') else ''}, lean {le['lean']} (untested)")
    return subject, "\n".join(lines)
