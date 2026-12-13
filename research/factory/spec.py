"""Strategy language. An invented strategy is DATA, never code: a direction, an entry
window, 1-4 conditions on as-of features, index stop/target/time exits and an option
vehicle. Anything outside the vocabulary or bounds is rejected, so an invented idea
cannot look ahead, read the locked window or touch the engine."""

import hashlib
import json

# name: (meaning for the inventor, lower bound, upper bound). All values are known at
# the CLOSE of the signal bar; nothing reads a later bar.
FEATURES = {
    "gap_pct": ("today's open vs previous close, %", -3.0, 3.0),
    "ret_open_pct": ("close vs today's open, %", -3.0, 3.0),
    "ret_3bar_atr": ("close minus close 3 bars earlier, in ATR", -6.0, 6.0),
    "dist_vwap_atr": ("close minus session typical-price VWAP proxy, in ATR", -6.0, 6.0),
    "dist_or_high_atr": ("close minus 09:15-09:30 opening-range high, in ATR (from 09:25 bar)", -8.0, 8.0),
    "dist_or_low_atr": ("close minus opening-range low, in ATR (from 09:25 bar)", -8.0, 8.0),
    "dist_prev_high_atr": ("close minus previous day high, in ATR", -15.0, 15.0),
    "dist_prev_low_atr": ("close minus previous day low, in ATR", -15.0, 15.0),
    "dist_prev_close_atr": ("close minus previous day close, in ATR", -15.0, 15.0),
    "ema_9_21_atr": ("EMA9 minus EMA21 of 5m closes, in ATR", -5.0, 5.0),
    "rsi14": ("RSI(14) of 5m closes", 0.0, 100.0),
    "bar_range_atr": ("signal bar high-low, in ATR", 0.0, 6.0),
    "atr_pct": ("5m ATR(14) as % of price", 0.0, 1.0),
    "day_range_atr": ("session high-low so far, in ATR", 0.0, 30.0),
    "vix": ("India VIX, latest 5m close", 8.0, 40.0),
    "vix_chg_pct": ("India VIX change vs previous VIX close, %", -30.0, 30.0),
    "rv_iv": ("5-day realised vol / previous VIX close (above 1 = options cheap)", 0.0, 3.0),
    "dte": ("calendar days to the traded weekly expiry (never 0)", 1.0, 8.0),
}
OPS = (">", ">=", "<", "<=")
DIRECTIONS = ("LONG", "SHORT")
VEHICLES = {"BUY": "buy the ATM option", "ITM": "buy the option 100 pts in the money",
            "SPREAD": "buy ATM, sell 150 pts further OTM (debit spread)"}
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri")
FIRST_ENTRY, LAST_ENTRY, LAST_EXIT = "09:20", "14:30", "15:10"
STOP_ATR, TARGET_ATR = (0.3, 4.0), (0.5, 10.0)


class SpecError(ValueError):
    pass


def _clock(value, name):
    if not (isinstance(value, str) and len(value) == 5 and value[2] == ":" and value.replace(":", "").isdigit()):
        raise SpecError(f"{name} must be HH:MM")
    if int(value[3:]) % 5:
        raise SpecError(f"{name} must be on a 5-minute bar")
    return value


def validate(raw) -> dict:
    """Return the canonical spec or raise SpecError. Unknown keys are rejected."""
    if not isinstance(raw, dict):
        raise SpecError("spec must be an object")
    allowed = {"name", "rationale", "direction", "entry_window", "conditions", "stop_atr",
               "target_atr", "exit_clock", "vehicle", "weekdays"}
    extra = set(raw) - allowed
    if extra:
        raise SpecError(f"unknown keys {sorted(extra)}")
    direction = raw.get("direction")
    if direction not in DIRECTIONS:
        raise SpecError("direction must be LONG or SHORT")
    window = raw.get("entry_window")
    if not (isinstance(window, (list, tuple)) and len(window) == 2):
        raise SpecError("entry_window must be [start, end]")
    start, end = _clock(window[0], "entry start"), _clock(window[1], "entry end")
    if not FIRST_ENTRY <= start <= end <= LAST_ENTRY:
        raise SpecError(f"entry window must lie within {FIRST_ENTRY}-{LAST_ENTRY}")
    conditions = raw.get("conditions")
    if not (isinstance(conditions, list) and 1 <= len(conditions) <= 4):
        raise SpecError("1 to 4 conditions required")
    canon = []
    for c in conditions:
        if not isinstance(c, dict) or set(c) != {"feature", "op", "value"}:
            raise SpecError("condition must be {feature, op, value}")
        if c["feature"] not in FEATURES:
            raise SpecError(f"unknown feature {c['feature']!r}")
        if c["op"] not in OPS:
            raise SpecError(f"unknown op {c['op']!r}")
        _, lo, hi = FEATURES[c["feature"]]
        if not isinstance(c["value"], (int, float)) or isinstance(c["value"], bool) or not lo <= c["value"] <= hi:
            raise SpecError(f"{c['feature']} value must be within [{lo}, {hi}]")
        canon.append({"feature": c["feature"], "op": c["op"], "value": round(float(c["value"]), 4)})
    stop = raw.get("stop_atr")
    if not isinstance(stop, (int, float)) or not STOP_ATR[0] <= stop <= STOP_ATR[1]:
        raise SpecError(f"stop_atr must be within {STOP_ATR}")
    target = raw.get("target_atr")
    if target is not None and (not isinstance(target, (int, float)) or not TARGET_ATR[0] <= target <= TARGET_ATR[1]):
        raise SpecError(f"target_atr must be null or within {TARGET_ATR}")
    exit_clock = _clock(raw.get("exit_clock"), "exit_clock")
    if not end < exit_clock <= LAST_EXIT:
        raise SpecError(f"exit_clock must be after the entry window and at most {LAST_EXIT}")
    vehicle = raw.get("vehicle")
    if vehicle not in VEHICLES:
        raise SpecError(f"vehicle must be one of {sorted(VEHICLES)}")
    weekdays = raw.get("weekdays") or list(WEEKDAYS)
    if not (isinstance(weekdays, list) and weekdays and set(weekdays) <= set(WEEKDAYS)):
        raise SpecError("weekdays must be a non-empty subset of Mon-Fri")
    return {"name": str(raw.get("name") or "")[:80], "rationale": str(raw.get("rationale") or "")[:600],
            "direction": direction, "entry_window": [start, end],
            "conditions": sorted(canon, key=lambda c: (c["feature"], c["op"], c["value"])),
            "stop_atr": round(float(stop), 3), "target_atr": None if target is None else round(float(target), 3),
            "exit_clock": exit_clock, "vehicle": vehicle,
            "weekdays": [d for d in WEEKDAYS if d in weekdays]}


def rule_part(spec):
    """The tradable rule only (name and rationale excluded)."""
    return {k: v for k, v in spec.items() if k not in ("name", "rationale")}


def spec_hash(spec) -> str:
    return hashlib.sha256(json.dumps(rule_part(spec), sort_keys=True).encode()).hexdigest()[:16]


def family(spec) -> str:
    """Same direction, vehicle and feature set: variants of one idea."""
    features = "+".join(sorted({c["feature"] for c in spec["conditions"]}))
    return f"{spec['direction']}:{spec['vehicle']}:{features}"


def vocabulary_text() -> str:
    lines = ["Features (each condition is feature op value; ops > >= < <=):"]
    lines += [f"- {name}: {meaning}; allowed value range [{lo}, {hi}]" for name, (meaning, lo, hi) in FEATURES.items()]
    lines += [f"Vehicles: " + "; ".join(f"{k} = {v}" for k, v in VEHICLES.items()),
              f"direction LONG (calls) or SHORT (puts); entry_window [start, end] within {FIRST_ENTRY}-{LAST_ENTRY} "
              f"on 5-minute bar starts; the first bar in the window meeting ALL conditions enters at its close; "
              f"one trade per day; stop_atr {STOP_ATR} and target_atr null or {TARGET_ATR} are index distances in "
              f"5m ATR; exit_clock after the window, at most {LAST_EXIT}; weekdays optional subset of Mon-Fri."]
    return "\n".join(lines)
