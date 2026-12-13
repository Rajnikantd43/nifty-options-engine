"""Decision-record schema, validation and code-checked conditions.

The AI never writes a number. Triggers, invalidations, stops and targets name a
level from the evidence packet (LEVELS); code resolves the name to the price it
had when the record was written and freezes it, so a later packet cannot move it.
A condition is checked on a CLOSED 5m bar only.
"""

ACTIONS = ("WAIT", "PREPARE_CANDIDATE", "INVALIDATE_CANDIDATE", "PROPOSE_PAPER_ENTRY")
STATES = ("TRENDING_UP", "TRENDING_DOWN", "BALANCING", "BREAKOUT_UP", "BREAKOUT_DOWN",
          "REJECTING_HIGH", "REJECTING_LOW", "TRANSITIONING", "UNCLEAR")
PLAYBOOKS = ("TREND_PULLBACK", "RANGE_FADE", "BREAKOUT", "EXPIRY_DAY", "NONE")
BIASES = ("CALL", "PUT", "NEUTRAL")
DIRECTIONS = ("CALL", "PUT", "NONE")
RELATIONS = ("NONE", "KEEP", "REVISE")
LEVELS = ("VWAP", "EMA20", "DAY_HIGH", "DAY_LOW", "OR_HIGH", "OR_LOW", "PDH", "PDL", "PDC",
          "SWING_HIGH", "SWING_LOW", "SUPPORT", "RESISTANCE", "CALL_WALL", "PUT_WALL")
# Stops and targets may also be a distance from the trigger level in ATR units, so a breakout
# to new highs (no named level above) can still state a target. Code computes the price.
ATR_DISTANCES = {"ATR_1": 1.0, "ATR_1_5": 1.5, "ATR_2": 2.0, "ATR_3": 3.0}
EXIT_LEVELS = (*LEVELS, *ATR_DISTANCES)
BARS = ("CLOSE", "HIGH", "LOW")
OPS = ("ABOVE", "BELOW")
EXPIRIES = (15, 30, 60)
MAX_TEXT = 300
MAX_ITEMS = 6

_CONDITION = {"type": "object", "additionalProperties": False, "required": ["bar", "op", "level"],
              "properties": {"bar": {"type": "string", "enum": list(BARS)},
                             "op": {"type": "string", "enum": list(OPS)},
                             "level": {"type": "string", "enum": ["NONE", *LEVELS]}}}
_TEXTS = {"type": "array", "items": {"type": "string"}}
SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["thesis", "market_state", "bias", "playbook", "supporting", "conflicting",
                 "missing_or_stale", "alternative", "call_case", "put_case", "wait_case",
                 "relation_to_active", "action", "direction", "trigger", "invalidation",
                 "stop_level", "target_level", "expiry_minutes"],
    "properties": {
        "thesis": {"type": "string"},
        "market_state": {"type": "string", "enum": list(STATES)},
        "bias": {"type": "string", "enum": list(BIASES)},
        "playbook": {"type": "string", "enum": list(PLAYBOOKS)},
        "supporting": _TEXTS, "conflicting": _TEXTS, "missing_or_stale": _TEXTS,
        "alternative": {"type": "string"},
        "call_case": {"type": "string"}, "put_case": {"type": "string"}, "wait_case": {"type": "string"},
        "relation_to_active": {"type": "string", "enum": list(RELATIONS)},
        "action": {"type": "string", "enum": list(ACTIONS)},
        "direction": {"type": "string", "enum": list(DIRECTIONS)},
        "trigger": _CONDITION, "invalidation": _CONDITION,
        "stop_level": {"type": "string", "enum": ["NONE", *EXIT_LEVELS]},
        "target_level": {"type": "string", "enum": ["NONE", *EXIT_LEVELS]},
        "expiry_minutes": {"type": "integer", "enum": list(EXPIRIES)},
    },
}


class RecordError(ValueError):
    pass


def _text(value, field):
    if not isinstance(value, str):
        raise RecordError(f"{field} is not text")
    return value.strip()[:MAX_TEXT]


def _texts(value, field):
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise RecordError(f"{field} is not a list of text")
    return [item.strip()[:MAX_TEXT] for item in value if item.strip()][:MAX_ITEMS]


def _choice(value, options, field):
    if value not in options:
        raise RecordError(f"{field}={value!r} is not allowed")
    return value


def _condition(value, field):
    if not isinstance(value, dict) or set(value) != {"bar", "op", "level"}:
        raise RecordError(f"{field} is not a condition")
    return {"bar": _choice(value["bar"], BARS, field), "op": _choice(value["op"], OPS, field),
            "level": _choice(value["level"], ("NONE", *LEVELS), field)}


def validate(raw):
    """Return a clean record dict or raise RecordError. Fails closed on anything odd."""
    if not isinstance(raw, dict):
        raise RecordError("record is not an object")
    missing = [key for key in SCHEMA["required"] if key not in raw]
    if missing:
        raise RecordError("missing " + ", ".join(missing))
    extra = sorted(set(raw) - set(SCHEMA["required"]))
    if extra:
        raise RecordError("unexpected " + ", ".join(extra))
    expiry = raw["expiry_minutes"]
    if isinstance(expiry, bool) or expiry not in EXPIRIES:
        raise RecordError(f"expiry_minutes={expiry!r} is not allowed")
    record = {
        "thesis": _text(raw["thesis"], "thesis"),
        "market_state": _choice(raw["market_state"], STATES, "market_state"),
        "bias": _choice(raw["bias"], BIASES, "bias"),
        "playbook": _choice(raw["playbook"], PLAYBOOKS, "playbook"),
        "supporting": _texts(raw["supporting"], "supporting"),
        "conflicting": _texts(raw["conflicting"], "conflicting"),
        "missing_or_stale": _texts(raw["missing_or_stale"], "missing_or_stale"),
        "alternative": _text(raw["alternative"], "alternative"),
        "call_case": _text(raw["call_case"], "call_case"),
        "put_case": _text(raw["put_case"], "put_case"),
        "wait_case": _text(raw["wait_case"], "wait_case"),
        "relation_to_active": _choice(raw["relation_to_active"], RELATIONS, "relation_to_active"),
        "action": _choice(raw["action"], ACTIONS, "action"),
        "direction": _choice(raw["direction"], DIRECTIONS, "direction"),
        "trigger": _condition(raw["trigger"], "trigger"),
        "invalidation": _condition(raw["invalidation"], "invalidation"),
        "stop_level": _choice(raw["stop_level"], ("NONE", *EXIT_LEVELS), "stop_level"),
        "target_level": _choice(raw["target_level"], ("NONE", *EXIT_LEVELS), "target_level"),
        "expiry_minutes": expiry,
    }
    if not record["thesis"]:
        raise RecordError("thesis is empty")
    if record["action"] in ("PREPARE_CANDIDATE", "PROPOSE_PAPER_ENTRY"):
        if record["direction"] == "NONE":
            raise RecordError("a candidate needs a direction")
        if record["bias"] != record["direction"]:
            raise RecordError("candidate direction disagrees with the stated bias")
        for field in ("trigger", "invalidation"):
            if record[field]["level"] == "NONE":
                raise RecordError(f"a candidate needs a {field} level")
        for field in ("stop_level", "target_level"):
            if record[field] == "NONE":
                raise RecordError(f"a candidate needs a {field}")
    return record


def freeze(condition, levels):
    """Resolve a named level to its price now. None when the level is unavailable."""
    if condition["level"] == "NONE":
        return None
    price = levels.get(condition["level"])
    if price is None:
        return None
    return {**condition, "price": float(price)}


def exit_price(name, levels, trigger_price, direction, atr, side):
    """Price of a stop (side=-1) or target (side=+1). ATR distances run from the trigger level."""
    if name in ATR_DISTANCES:
        if not atr or trigger_price is None:
            return None
        sign = 1 if direction == "CALL" else -1
        return round(trigger_price + side * sign * ATR_DISTANCES[name] * atr, 2)
    value = levels.get(name)
    return None if value is None else float(value)


def met(condition, bar):
    """Is a frozen condition true on this closed bar? bar = {open, high, low, close}."""
    value = float(bar[{"CLOSE": "close", "HIGH": "high", "LOW": "low"}[condition["bar"]]])
    return value > condition["price"] if condition["op"] == "ABOVE" else value < condition["price"]


def describe(condition):
    if not condition:
        return "none"
    price = f" {condition['price']:.2f}" if "price" in condition else ""
    return f"5m {condition['bar'].lower()} {condition['op'].lower()} {condition['level']}{price}"
