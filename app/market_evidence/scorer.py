"""Research summary: per-family views, contradictions, and an EXPERIMENTAL score.

Nothing here controls trading. Correlated inputs are one family with ONE vote
(EMA20, EMA50, trend efficiency and the regime label are the single TREND vote),
so the same information is never counted three times.

Direction families and votes (+1 bullish, -1 bearish, 0 neutral, None = no data):
  TREND        regime TRENDING_UP / TRENDING_DOWN (else 0)
  LEVELS       latest acceptance at the nearest level: ACCEPTED_ABOVE +1, ACCEPTED_BELOW -1;
               rejections are recorded but do NOT vote (a sweep does not imply reversal)
  FUTURES      futures bar direction when RVOL >= rvol_high and spot agrees (else 0)
  ORDER_FLOW   BUY/SELL_PRESSURE_EFFECTIVE +/-1, weight order_flow_weight (approximate)
Volatility and options context are STATE only: they never vote.

bullish_evidence / bearish_evidence = weighted sums of positive / negative votes.
conflict_score = min(bull, bear) / max(bull, bear), 0 when one side is empty.
data_quality_score = available core inputs / core inputs.
"""

CORE = (("structure", "regime"), ("structure", "atr"), ("levels", "level_interaction"),
        ("futures", "futures_volume_5m"), ("futures", "futures_rvol"), ("order_flow", "imbalance"),
        ("volatility", "india_vix"), ("volatility", "atm_iv"), ("options", "atm_strike"),
        ("options", "ce_volume_5m"))


def _status(groups, g, name):
    item = groups.get(g, {}).get(name)
    return item.status if item is not None else "MISSING"


def _value(groups, g, name):
    item = groups.get(g, {}).get(name)
    return item.value if item is not None and item.ok else None


def family_votes(groups, cfg):
    votes = {}
    regime = _value(groups, "structure", "regime")
    votes["TREND"] = None if regime is None else (1 if regime == "TRENDING_UP" else -1 if regime == "TRENDING_DOWN" else 0)
    interaction = _value(groups, "levels", "level_interaction")
    if interaction is None:
        votes["LEVELS"] = None
    else:
        votes["LEVELS"] = 1 if interaction.startswith("ACCEPTED_ABOVE") else -1 if interaction.startswith("ACCEPTED_BELOW") else 0
    direction = _value(groups, "futures", "futures_price_direction")
    rvol = _value(groups, "futures", "futures_rvol")
    agree = _value(groups, "futures", "spot_futures_direction_agreement")
    if direction is None or rvol is None:
        votes["FUTURES"] = None
    elif rvol >= cfg.rvol_high and agree is True and direction in ("UP", "DOWN"):
        votes["FUTURES"] = 1 if direction == "UP" else -1
    else:
        votes["FUTURES"] = 0
    state = _value(groups, "order_flow", "absorption_state")
    if state is None or state == "UNKNOWN":
        votes["ORDER_FLOW"] = None
    else:
        votes["ORDER_FLOW"] = 1 if state == "BUY_PRESSURE_EFFECTIVE" else -1 if state == "SELL_PRESSURE_EFFECTIVE" else 0
    return votes


def contradictions(groups, votes):
    out = []
    state = _value(groups, "order_flow", "absorption_state") or ""
    if votes.get("TREND") == 1 and state == "BUY_PRESSURE_ABSORBED":
        out.append("bullish trend but buy pressure absorbed")
    if votes.get("TREND") == -1 and state == "SELL_PRESSURE_ABSORBED":
        out.append("bearish trend but sell pressure absorbed")
    if votes.get("TREND") and votes.get("LEVELS") and votes["TREND"] != votes["LEVELS"]:
        out.append("trend and level acceptance point opposite ways")
    if votes.get("TREND") and votes.get("FUTURES") and votes["TREND"] != votes["FUTURES"]:
        out.append("trend and futures participation point opposite ways")
    if _value(groups, "futures", "spot_futures_direction_agreement") is False:
        out.append("spot and futures moved opposite ways this bar")
    interaction = _value(groups, "levels", "level_interaction") or ""
    if interaction.startswith("REJECTED") and votes.get("TREND"):
        out.append(f"{interaction.lower()} while trend is {'up' if votes['TREND'] > 0 else 'down'}")
    return out


def summarise(groups, existing_candidate, cfg) -> dict:
    votes = family_votes(groups, cfg)
    weights = {"TREND": 1.0, "LEVELS": 1.0, "FUTURES": 1.0, "ORDER_FLOW": cfg.order_flow_weight}
    bull = sum(weights[k] for k, v in votes.items() if v == 1)
    bear = sum(weights[k] for k, v in votes.items() if v == -1)
    conflict = (min(bull, bear) / max(bull, bear)) if bull > 0 and bear > 0 else 0.0
    quality = sum(_status(groups, g, n) == "AVAILABLE" for g, n in CORE) / len(CORE)
    voted = sum(weights[k] for k, v in votes.items() if v is not None)
    experimental = (bull - bear) / voted if voted > 0 else None
    if quality < cfg.min_data_quality or voted == 0:
        recommendation = "INSUFFICIENT_DATA"
    elif conflict >= cfg.conflict_high:
        recommendation = "CONFLICT"
    elif bull - bear >= cfg.support_margin:
        recommendation = "BULLISH_SUPPORT"
    elif bear - bull >= cfg.support_margin:
        recommendation = "BEARISH_SUPPORT"
    else:
        recommendation = "NEUTRAL"
    relation = relation_to_existing(recommendation, existing_candidate)
    return {"family_votes": votes, "bullish_evidence": bull, "bearish_evidence": bear,
            "conflict_score": round(conflict, 4), "data_quality_score": round(quality, 4),
            "EXPERIMENTAL_EVIDENCE_SCORE": None if experimental is None else round(experimental, 4),
            "experimental_score_note": "research only; never controls trading in v1",
            "shadow_recommendation": recommendation, "relation_to_existing": relation,
            "contradictions": contradictions(groups, votes),
            "views": {"structure": _view(votes["TREND"]), "levels": _view(votes["LEVELS"]),
                      "futures_participation": _view(votes["FUTURES"]),
                      "order_flow": _value(groups, "order_flow", "absorption_state") or "UNKNOWN",
                      "volatility": _value(groups, "volatility", "vol_regime") or "UNKNOWN",
                      "options_context": "STATE_ONLY"}}


def _view(vote):
    return {1: "BULLISH", -1: "BEARISH", 0: "NEUTRAL"}.get(vote, "UNKNOWN")


def relation_to_existing(recommendation, candidate):
    """Evaluation groups A-D: SUPPORTS / CONFLICTS / NEUTRAL / INSUFFICIENT_DATA (+ NO_CANDIDATE)."""
    if candidate not in ("CALL_CANDIDATE", "PUT_CANDIDATE"):
        return "NO_CANDIDATE"
    if recommendation == "INSUFFICIENT_DATA":
        return "INSUFFICIENT_DATA"
    bullish = candidate == "CALL_CANDIDATE"
    if recommendation == ("BULLISH_SUPPORT" if bullish else "BEARISH_SUPPORT"):
        return "SUPPORTS"
    if recommendation in ("BULLISH_SUPPORT", "BEARISH_SUPPORT", "CONFLICT"):
        return "CONFLICTS"
    return "NEUTRAL"
