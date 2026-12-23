# NA1: frozen next test (noise-area momentum on the owner's own data)

Status: **not run.** Nothing here has shown an edge. NA1 is a new registration of an idea (H1) that
narrowly failed its in-sample gate in [EDGE_RESEARCH_DEC23.md](EDGE_RESEARCH_DEC23.md). It is written before
anyone looked at this rule on 2022-2026 data. Related breakout rules in this repository (S13, S15, B1,
opening range, trend day) already failed on 2022 onwards, so a FAIL is the more likely result.

## Rule (5-minute bars, buy-only, one lot, one trade a day)

1. For each half-hour clock from 10:00 to 14:30, s = mean over the previous 14 sessions of
   abs(close at that clock / day open - 1).
2. Upper = max(day open, previous close) x (1 + s). Lower = min(day open, previous close) x (1 - s).
3. The first half-hour close above Upper buys the ATM CE; below Lower buys the ATM PE.
4. Exit at the first later half-hour close back inside that clock's band, or at 15:10.
5. Loss stop: once the option has lost Rs 3,000 on a 5-minute close, exit at the next bar.
6. Strike: nearest 50 to the index at the decision. Expiry: nearest listed one from tomorrow on.
7. Fill at the open of the bar after the decision. For the option that is its first traded print in that bar;
   with no print the trade is UNPRICED and counted, never estimated.

The exit is 15:10, not the 15:15 of H1, because the cash index has a closing auction since August 2026.

## Stages

| Stage | Data | Pass needs all of |
|---|---|---|
| **A: index** | Upstox 5-minute NIFTY, 3 Jan 2022 to 9 Oct 2026 | at least 500 trades; one-sided 95% weekly-block lower bound above 0; mean at least **11.4 points** (scaled to NIFTY 25,000) |
| **B: real option prints** | Expired 5-minute option candles, 1 Oct 2024 to 9 Oct 2026. Opens only after A passes | at least 200 priced trades and 90% priced; mean net rupees above 0 at the assumed spread and at twice it; better than buying the opposite option at the same times |

- 11.4 points is the break-even of the 2011-2018 model (below that, costs and decay win).
- Sessions from 12 Oct 2026 are the project's reserved forward period. The code refuses them.
- Costs: engine charges plus a half-spread of max(Rs 0.25, 0.25% of premium) a side. Prints are not quotes.

## Sample size

In-sample standard deviation: 116 index points, or Rs 4,280 of model P&L, a trade; about 0.53 trades a session.

| Question | Trades for 80% power (one-sided 5%) |
|---|---|
| Index edge of 20 points (all of the 2011-2018 effect) | 208 |
| Index edge of 10 points (half) | 832 |
| Rs 315 net per option trade (the full model effect) | about 1,140, roughly 9 years |

Stage A should give about 600 trades. If the true edge is 20 points it passes about 97% of the time; at 10
points, about 38%; at zero, under 1%. Option rupees are far too noisy to prove an edge in a year of paper
trading. So A then B decides whether NA1 deserves a paper tracker, never whether it deserves money.

## Command

```powershell
.\.venv\Scripts\python.exe -m research.download_history --from 2022-01      # only if data is missing
.\.venv\Scripts\python.exe -m research.edge_dec23.na1 C:\NiftyData\history          # stage A
.\.venv\Scripts\python.exe -m research.edge_dec23.na1 C:\NiftyData\history --stage-b
```

Results append to `<history>/assessments/na1_ledger.jsonl`. One attempt: no parameter changes after stage A.
