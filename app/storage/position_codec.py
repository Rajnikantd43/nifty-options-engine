"""Versioned JSON cell inside CSV for lossless paper-position recovery."""

from dataclasses import asdict
from datetime import datetime
import json
import math

from app.market_data.models import (
    Confidence, ContractChoice, Direction, EntryPlan, ExitReason, OptionType, PaperPosition,
)
from app.utils.time_utils import parse_iso


def encode(position: PaperPosition) -> str:
    return json.dumps({"version": 1, "position": asdict(position)},
                      default=lambda value: value.isoformat() if isinstance(value, datetime) else str(value),
                      allow_nan=False, separators=(",", ":"))


def decode(text: str) -> PaperPosition:
    """Reject corrupt state instead of guessing stops, size, or remaining units."""
    document = json.loads(text)
    if document.get("version") != 1:
        raise ValueError("Unsupported recovery schema")
    values = document["position"]
    def finite(node):
        if isinstance(node, dict):
            for item in node.values():
                finite(item)
        elif isinstance(node, list):
            for item in node:
                finite(item)
        elif isinstance(node, float) and not math.isfinite(node):
            raise ValueError("Non-finite recovery value")
    finite(values)
    values["direction"] = Direction(values["direction"])
    values["confidence"] = Confidence(values["confidence"])
    values["opened_at"] = parse_iso(values["opened_at"])
    if values["closed_at"]:
        values["closed_at"] = parse_iso(values["closed_at"])
    if values["exit_reason"]:
        values["exit_reason"] = ExitReason(values["exit_reason"])
    for key in ("thesis", "evidence"):
        values[key] = tuple(values[key])
    contract = values["contract"]
    contract["option_type"] = OptionType(contract["option_type"])
    for key in ("reasons", "rejected"):
        contract[key] = tuple(contract[key])
    values["contract"] = ContractChoice(**contract)
    plan = values["plan"]
    plan["direction"] = Direction(plan["direction"])
    plan["basis"] = tuple(plan["basis"])
    values["plan"] = EntryPlan(**plan)
    if (type(values["is_open"]) is not bool or type(values["partial_exit_done"]) is not bool
            or any(type(values[k]) is not int for k in ("quantity", "remaining_quantity", "lots"))
            or not 0 <= values["remaining_quantity"] <= values["quantity"]
            or values["quantity"] <= 0 or values["lots"] <= 0
            or (values["is_open"] and values["remaining_quantity"] == 0)
            or values["entry_premium"] <= 0
            or values["plan"].direction is not values["direction"]):
        raise ValueError("Invalid paper-position recovery state")
    expected = OptionType.CE if values["direction"] is Direction.CALL else OptionType.PE
    if values["contract"].option_type is not expected:
        raise ValueError("Position direction mismatch")
    return PaperPosition(**values)
