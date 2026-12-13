"""Strategy candidate contract, append-only register and contextual selector.

Complements research/lab/contracts.py (which describes an EXPERIMENT) with the
deployable-side description of a CANDIDATE: what it needs, when it applies, what it
would do, and the evidence status that decides whether it may speak at all.

Immutability: (strategy_id, version) is registered once with a digest of every rule
field. Re-registering the same pair with different rules is refused, so a candidate
cannot rewrite its rules after seeing results under the same version. A changed rule
is a new version (and, under the lab rules, a new pre-registration).

The selector never invents a trade: only candidates with status SHADOW_FORWARD may
propose (to the shadow log), and nothing is PAPER_CANDIDATE until prospective
evidence exists. With no eligible candidate the answer is NO_TRADE with reasons.
"""

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from pathlib import Path


class Status(StrEnum):
    PROPOSED = "PROPOSED"                  # specified, awaiting owner approval
    REJECTED = "REJECTED"                  # failed a registered test after costs
    EXPLORATORY = "EXPLORATORY"            # tested only on exposed data
    SHADOW_FORWARD = "SHADOW_FORWARD"      # frozen, logged prospectively, never trades
    PAPER_CANDIDATE = "PAPER_CANDIDATE"    # prospective evidence passed; owner decides
    RETIRED = "RETIRED"


BASELINE_ID = "NO-TRADE"            # the first-class abstention baseline: what select() returns as None
RULE_FIELDS = ("hypothesis", "regimes", "required_data", "entry_rule", "exit_rule", "stop_rule",
               "target_rule", "invalidation", "vehicle", "cost_model", "risk_limits", "windows")
MAY_PROPOSE = {Status.SHADOW_FORWARD}


@dataclass(frozen=True)
class StrategyCandidate:
    strategy_id: str
    version: str
    hypothesis: str
    regimes: tuple[str, ...]                    # applicable regime labels, or ("ANY",)
    required_data: tuple[tuple[str, int], ...]  # (source, max age seconds)
    entry_rule: str
    exit_rule: str
    stop_rule: str
    target_rule: str
    invalidation: str
    vehicle: str
    cost_model: str
    risk_limits: str
    windows: dict                               # registered evaluation windows
    exposure: tuple[str, ...]                   # windows already seen by humans or selection
    status: Status
    rejection_reason: str = ""
    evidence: tuple[str, ...] = ()              # assessment / report references
    post_hoc: bool = False
    notes: dict = field(default_factory=dict)

    def __post_init__(self):
        for name in ("strategy_id", "version"):
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", getattr(self, name)):
                raise ValueError(f"invalid {name}")
        if self.status is Status.REJECTED and not self.rejection_reason:
            raise ValueError("a REJECTED candidate must say why")
        if not self.regimes or not self.required_data:
            raise ValueError("regimes and required_data are required")

    def rules_digest(self) -> str:
        rules = {k: getattr(self, k) for k in RULE_FIELDS}
        return hashlib.sha256(json.dumps(rules, sort_keys=True, default=str).encode("utf-8")).hexdigest()

    def to_dict(self):
        data = asdict(self)
        data["status"] = self.status.value
        data["rules_digest"] = self.rules_digest()
        return data


def register(path: Path, candidate: StrategyCandidate) -> bool:
    """Append once. Same (id, version, digest) again: no-op (False). Same id+version with
    different rules: ValueError. Status changes are appended as new lines (audit trail)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    digest = candidate.rules_digest()
    lines = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x] if path.exists() else []
    same = [r for r in lines if r["strategy_id"] == candidate.strategy_id and r["version"] == candidate.version]
    if any(r["rules_digest"] != digest for r in same):
        raise ValueError(f"{candidate.strategy_id} {candidate.version}: rules differ from the registered version; "
                         "register a new version")
    if same and same[-1]["status"] == candidate.status.value and same[-1]["rejection_reason"] == candidate.rejection_reason:
        return False
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(candidate.to_dict(), sort_keys=True, default=str) + "\n")
    return True


def latest(path: Path) -> dict[tuple[str, str], dict]:
    path = Path(path)
    out = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if line:
                r = json.loads(line)
                out[(r["strategy_id"], r["version"])] = r
    return out


def select(candidates, regime: str, data_age_seconds: dict[str, float]):
    """(chosen | None, reasons). Context-aware but evidence-first: a candidate must be
    allowed to propose, apply to the regime, and have every required input fresh."""
    reasons, eligible = [], []
    for c in candidates:
        tag = f"{c.strategy_id}@{c.version}"
        if c.strategy_id == BASELINE_ID:
            continue                                     # the fallback, never a competitor
        if c.status not in MAY_PROPOSE:
            reasons.append(f"{tag}: status {c.status.value}")
            continue
        if "ANY" not in c.regimes and regime not in c.regimes:
            reasons.append(f"{tag}: not applicable in {regime}")
            continue
        stale = [s for s, limit in c.required_data
                 if data_age_seconds.get(s) is None or data_age_seconds[s] > limit]
        if stale:
            reasons.append(f"{tag}: stale or missing {stale}")
            continue
        eligible.append(c)
    if not eligible:
        return None, reasons or ["no candidates registered"]
    if len(eligible) > 1:
        return None, reasons + [f"{len(eligible)} eligible candidates; no registered rule ranks them -> NO_TRADE"]
    return eligible[0], reasons
