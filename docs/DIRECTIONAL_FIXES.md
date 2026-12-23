# Directional fixes (23 Dec 2026)

Three evidence rules argue in the wrong direction. They are corrected behind one switch,
`DIRECTIONAL_FIXES`, which is **off** by default: with it off, signals and exits are unchanged.

| Rule | Original behaviour | Corrected |
|---|---|---|
| Short covering at the ATM strike (`option_metrics.directional_bias`) | Call writers covering counts as **bearish**, put writers covering as **bullish**. The evidence layer's own unwinding rule says the opposite | Call covering is bullish, put covering bearish |
| Failed breakout, scoring (`evidence._structure_evidence`) | The side is guessed from the overall structure. A failed **upside** breakout in a range or a downtrend adds **bullish** score; a failed breakdown in an uptrend adds bearish score | The side that failed is measured: a failed upside breakout is bearish, a failed breakdown bullish |
| Failed breakout, exit (`exit_engine._soft_exits`) | Either failure closes either position, so a failed breakdown (good news) closes a call | Only a failure against the position closes it |

One missing mirror is added under the same switch: calls written just overhead close a long call, but
puts written just below did not close a long put.

## This is not evidence of an edge

These are logic errors, and correcting them may still make results worse. No recorded or historical
data was available when the change was made, so its effect on results is **unknown**.

## How to decide

1. How often it matters, on recorded sessions (signals only, no P&L):

   ```powershell
   .\.venv\Scripts\python.exe -m scripts.check_directional_fixes
   ```

2. Whether it helps after costs, on the in-sample window. Both variants are registered in
   `research/run_variants.py` before any result:

   ```powershell
   .\.venv\Scripts\python.exe -m research.run_variants baseline_dec23 directional_fixes_dec23
   .\.venv\Scripts\python.exe -m research.evaluate baseline_dec23 directional_fixes_dec23
   ```

3. Out-of-sample only after an in-sample PASS, as for every other variant.

Turning it on during a forward test starts a new sample: do not pool trades from before and after.
