"""Future evidence gate: interface only in v1.

`evaluate_evidence_gate` will one day return ALLOW / BLOCK / NEUTRAL /
INSUFFICIENT_DATA for an existing candidate. Activating it needs a separate
pre-registered validation and owner approval. In v1 it ALWAYS returns NEUTRAL,
whatever the evidence says, and nothing in the engine calls it.
"""

ALLOW, BLOCK, NEUTRAL, INSUFFICIENT_DATA = "ALLOW", "BLOCK", "NEUTRAL", "INSUFFICIENT_DATA"
SUPPORTED_MODES = ("off", "shadow")


def evaluate_evidence_gate(existing_candidate, evidence_result, mode="shadow") -> str:
    """v1: NEUTRAL always (shadow); there is no blocking path to switch on by accident."""
    return NEUTRAL
