"""Market Evidence Layer v1 (shadow only; docs/STRATEGY_LAB.md, 2026-11-06).

Describes the market state around each completed 5-minute cycle: structure,
reference levels, futures participation, approximate order flow, volatility and
option context. It is NOT assumed alpha. FVG, sweeps, pivots, EMA, volume, OI,
IV and order flow all failed as standalone edges in earlier research; v1 only
records them so their incremental value over the current engine can be measured.

Invariants (tested):
* The engine's decision path never reads anything from this package. The runner
  hands an immutable copy of a finished cycle to a separate daemon worker.
* Missing evidence is never a zero: every observation carries a status.
* `gate.evaluate_evidence_gate` always returns NEUTRAL in v1.
"""

EVIDENCE_VERSION = "market-evidence-v1-2026-11-06"
