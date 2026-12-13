# Offline flexibility experiment

This is a sensitivity comparison of independent recorded observations, NOT a
profitability backtest, reconstructed portfolio, or a change to the live profile.

Profiles:
- Recorded rules (normally minimum reward/risk 1.5, clearance 0.8 ATR).
- Minimum reward/risk 1.3.
- Minimum reward/risk 1.3 plus clearance 0.5 ATR only for a matching confirmed
  BREAKOUT_UP/CALL or BREAKOUT_DOWN/PUT structure. Other structures retain 0.8 ATR.

Capital, planned risk percentage, daily loss limits, stale-data requirements,
score thresholds and time limits remain as recorded. No environment settings
are changed. The new strategy field defaults to 0.8 and is overridden only by
the research script. Existing recorded configurations load with that default.

```powershell
.\.venv\Scripts\python.exe scripts\check_flexibility.py --date 2026-10-09
```

The script snapshots recorded decision rows, uses the production analysis/risk
engine, and writes `data/research/flexibility-YYYY-MM-DD.json`. It makes no
provider calls, sends no remote alerts, and writes no trading journals. Rows
with a different capital allocation from today's configured capital are skipped.

Each observation starts with an empty position and fresh daily state, so daily
losses, cooldowns and simultaneous positions are not reproduced. Hypothetical
fills, transaction costs and P&L are deliberately not estimated from this test.
The saved AI review can be reused only for the same deterministic candidate.
New candidates in AI-enabled sessions are blocked pending a new review; their
original NO_TRADE review cannot be treated as approval. They need separate
prospective paper validation before considering adoption.

Initial October 9 sample: 19 observations. Recorded rules and 1.3 reward/risk
each produced 14 NO_TRADE and five blocked signals. The combined experimental
profile produced nine NO_TRADE and ten blocked signals, including five new
candidates without valid historical AI reviews. No approved paper entry.

At 09:40 the selected 65-unit lot required approximately Rs 9,994 premium and
Rs 1,281 modelled stop risk against Rs 10,000 capital and a Rs 100 risk budget.
This is a sizing constraint; loosening signal filters does not resolve it.
Modelled stop risk is not a guaranteed maximum loss. No higher risk allocation
was enabled. Live parameters remain unchanged pending sufficient evidence.
