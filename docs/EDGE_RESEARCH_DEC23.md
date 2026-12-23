# Edge research, 23 December 2026: registration

Written before any hypothesis outcome was computed. The hash of this section and the time are
logged in `research/edge_dec23/REGISTRATION.txt`. Results go in a separate section below the
marker line at the end; nothing above that line may change afterwards.

Known before registration (disclosed): data quality checks, the level of implied volatility on
four option sessions, and the earlier results of this repository. No conditional return, trade
or P&L of any rule below had been computed.

## Data

| Item | Value |
|---|---|
| Index minutes | `github.com/aeron7/nifty-banknifty-intraday-data`, commit `906fc2378b82e50de78f62844a3ecb3f9306a85d`. NIFTY, BANKNIFTY, INDIAVIX, NIFTY_F1, 1-minute OHLC |
| Range used | Feb 2011 to Feb 2023 (VIX minutes start in late 2010) |
| Licence | None stated. Used locally for research only; not copied into this repository, not redistributed |
| Stamps | Index bars carry their END time (first bar 09:16); option bars carry their START time (09:15) |
| Independent check | 5 days of tick data (`ShabbirHasan1/NSE-Data`, commit `0ad28e99`): median minute-close difference 0.00 points at zero offset, 2 to 5 points one minute off |
| Official closes | 8 closes recalled from memory, not downloaded: last-30-minute mean within 3 points on all 8 |
| Option prints | 4 sessions only (17 Oct 2019, 4 Jun 2020, 7 Jul 2020, 4 Jun 2021). Used to calibrate, never to test |
| Unusable sessions | Fewer than 360 NIFTY minutes, fewer than 315 VIX minutes, VIX outside 5 to 100, or a 3% one-minute jump |

## Windows

- **In-sample (IS):** 2011-02-01 to 2018-12-31.
- **Out-of-sample (OOS):** 2019-01-01 to 2023-02-28. Opened only for a hypothesis that passes IS.
  The project's earlier studies saw 2022 onwards on 5-minute data for other rules; 2019-2021 is new to it.
- **Not covered:** March 2023 to today, including Tuesday expiry and the August 2026 closing auction.
  Any survivor still needs the owner's Upstox history for that period.

## Pricing: a MODEL, not option quotes

- Index prices are scaled so the entry spot is 25,000; 1 lot is 65. This asks what the rule would pay at
  today's contract size and costs.
- Black-Scholes, ATM strike (nearest 50) at the decision, nearest weekly expiry no earlier than tomorrow.
  Weekly NIFTY options did not exist before February 2019, so the IS vehicle is counterfactual.
- Implied volatility = 0.85 x India VIX at that minute (four real sessions: 0.74 to 0.94 for the nearest
  expiry), so real VIX changes move the price.
- **Primary clock: SESSION** (a full day of decay inside each session). The four real days sit between
  this and the kinder CALENDAR clock, which is a sensitivity only.
- **Costs:** December 2026 charges (`app/positions/charges.py`) plus a half-spread of max(Rs 0.25, 0.25% of
  premium) a side. The spread is an assumption.
- **Fills:** decide on a closed minute, fill at the next minute's open. The delay test fills 5 minutes later still.
- **Loss stop:** when the mid-price loss reaches Rs 3,000 at a minute close, exit at the next open.
- **R** = Rs 3,000, the owner's day-loss limit.

## Hypotheses (six, all buy-only)

`sd` = prior session's closing VIX / 100 / sqrt(252). `PC` = prior session's last minute close.

| ID | Mechanism and payer | Exact rule |
|---|---|---|
| **H1 noise area** | Trend days fed by hedgers and stop-outs; payer: intraday faders. Zarattini, Aziz, Barbon 2024 on SPY | For each clock time, average absolute move from the open over the prior 14 sessions = s. Upper = max(open, PC) x (1+s); lower = min(open, PC) x (1-s). At 10:00, 10:30 ... 14:30: first close above upper buys CE, below lower buys PE. Exit at the first later half-hour close back inside that band, else 15:15. One trade a day |
| **H2 expiry reversal** | SEBI's July 2025 order alleges morning pushes reversed after about 11:49 on expiry days; payer: those who follow the push | Expiry sessions only (NIFTY monthly; any Thursday expiry from 27 May 2016 when weekly Bank Nifty options began). At 11:50, if the move from the day's open is at least 0.5 sd, buy the option against it. Exit 15:15 |
| **H3 late chase** | Short-gamma dealers and leveraged holders must trade with a large move into the close; payer: those hedgers. Baltussen et al. 2021. A conditional relative of study M2 | At 14:45, if abs(close/PC - 1) is at least 1.0 sd, buy in that direction. Exit 15:20 |
| **H4 cheap convexity** | Implied lags a burst of realised volatility; Nifty sellers are paid overnight, not intraday (J. Futures Markets 2024); payer: sellers who anchor on old volatility | Realised volatility of the last 5 sessions (5-minute returns plus overnight) divided by VIX. If the prior session's ratio is at or above the 80th percentile of the preceding 250 sessions, buy the ATM CE and PE at 09:20. Exit 15:15 |
| **H5 bank lead** | Foreign flows reach banks first and spread to the index; payer: slow index arbitrage | At 10:15, residual = Bank Nifty return since open - beta x NIFTY return, beta and residual sd from the prior 60 sessions at the same clock. If abs(z) is at least 1, buy NIFTY options in the residual's direction. Exit 15:15 |
| **H6 turn of month** | Month-end and early-month savings flows; payer: price-insensitive allocators | Buy ATM CE at 15:15 on the session before the month's last session. Expiry: nearest one after the exit day. Exit 15:15 on the third session of the new month |

Considered and not registered: RBI, budget, election and Fed days (too few events for any power, and no
verified date list), GIFT Nifty lead-lag (no data), closing-auction flows (starts Aug 2026, no data),
expiry-afternoon option purchase (needs real option prices).

## Metric, correction and decision

- **Primary metric:** mean model net rupees per trade for one lot, primary assumptions.
- **Uncertainty:** weekly block bootstrap (10,000 draws, seed 20261223), as in `research/evaluate.py`.
- **Multiplicity:** Holm across the six one-sided bootstrap p-values, 5% family-wise.
- **IS PASS needs all of:**
  1. at least 100 trades (H6: 80);
  2. Holm-adjusted p below 0.05;
  3. mean net above 0 at twice the spread;
  4. mean net above 0 with the 5-minute delay;
  5. mean above the 95th percentile of 2,000 random-entry draws (same clock times and holding rule, random
     sessions and, for directional rules, random direction);
  6. a positive mean in at least 5 of the 8 IS years.
- **OOS PASS:** one-sided 95% lower bound above 0, and conditions 3 and 4 again.
- **Kill:** anything else. No parameter is changed after a failure; a changed rule is a new hypothesis.
- **Sensitivities (reported, never used to pass):** CALENDAR clock, IV = 1.0 x VIX, no loss stop, IV one
  point lower at exit, gross index points.
- **Expected power:** with a trade sd near Rs 3,500, 400 trades detect about Rs 440 a trade (80% power,
  one-sided 5%); 100 trades about Rs 870. Smaller effects can be missed.

<!-- RESULTS BELOW THIS LINE -->

# Results (added after the runs)

**Nothing survived. No strategy was added to the engine.** One rule (H3) passed in-sample and failed
out-of-sample. One (H1) missed the in-sample gate narrowly and was stopped there.

Rupees are **model** values for one lot of 65 at NIFTY 25,000, after December 2026 charges and the assumed
spread. They are not option quotes.

## In-sample, 2011-02-01 to 2018-12-31

| ID | Trades | Net per trade | 95% interval | R | Index points | Holm p | Net at 2x spread | Net, 5 min late | Random entry (mean / 95th pct) | Max drawdown | Verdict |
|---|---:|---:|---|---:|---:|---:|---:|---:|---|---:|---|
| H1 noise area | 1,010 | +315 | 56 to 583 | +0.11 | +20.1 | 0.052 | +256 | +233 | -309 / -136 | -56,548 | **FAIL** (Holm only) |
| H2 expiry reversal | 37 | +101 | -1,354 to 1,793 | +0.03 | +14.2 | 1.000 | +36 | -189 | -566 / +598 | -26,975 | **FAIL**, too few trades to judge |
| H3 late chase | 360 | +590 | 354 to 830 | +0.20 | +22.6 | 0.001 | +533 | +484 | +117 / +344 | -12,962 | **PASS** |
| H4 cheap convexity | 365 | -845 | -1,234 to -425 | -0.28 | n/a | 1.000 | -960 | -908 | -1,028 / -715 | -308,305 | **FAIL** |
| H5 bank lead | 524 | -1,037 | -1,375 to -681 | -0.35 | -8.7 | 1.000 | -1,094 | -982 | -480 / -122 | -543,230 | **FAIL** |
| H6 turn of month | 90 | +2,235 | -116 to 4,812 | +0.74 | +80.4 | 0.161 | +2,147 | +2,583 | +1,238 / +3,853 | -50,294 | **FAIL** (Holm, random entry) |

Mean net by year (trades):

| ID | 2011 | 2012 | 2013 | 2014 | 2015 | 2016 | 2017 | 2018 |
|---|---|---|---|---|---|---|---|---|
| H1 | 626 (127) | 163 (118) | 537 (128) | -48 (121) | 535 (132) | 756 (133) | -54 (113) | -61 (138) |
| H2 | 4,669 (3) | -3,048 (1) | -3,632 (2) | -3,368 (3) | none | -518 (8) | 2,714 (9) | -922 (11) |
| H3 | 1,248 (43) | 561 (40) | 390 (51) | 624 (46) | 456 (49) | 683 (49) | 203 (37) | 539 (45) |
| H4 | -1,513 (17) | -1,238 (38) | -641 (59) | -489 (55) | -818 (40) | -134 (41) | -1,650 (58) | -647 (57) |
| H5 | -1,913 (57) | -1,393 (65) | -1,051 (81) | -733 (69) | 334 (36) | -779 (75) | -981 (63) | -1,279 (78) |
| H6 | 7,837 (9) | 7,012 (11) | -2,281 (12) | 6,499 (11) | 3,385 (12) | 710 (12) | -1,594 (12) | -1,881 (11) |

## Out-of-sample, H3 only, 2019-01-01 to 2023-02-28 (opened once)

| Trades | Net per trade | 95% interval | R | Index points | One-sided p | Net at 2x spread | Net, 5 min late | Max drawdown | Verdict |
|---:|---:|---|---:|---:|---:|---:|---:|---:|---|
| 172 | +121 | -339 to 649 | +0.04 | +8.6 (-5.2 to 24.5) | 0.31 | +59 | +66 | -38,807 | **FAIL** |

- By year: 2019 +104 (37), 2020 +1,103 (39), 2021 -223 (36), 2022 -289 (51), 2023 -364 (9).
- All of the gain is 2020. The effect shrank by about 60% in points and was negative from 2021.
- The interval is wide, so this does not prove the effect is zero. It fails the rule set in advance, and it
  agrees with the project's own study M2, which found no usable late-day effect from 2022.

## Sensitivities (mean net per trade; reported, not used)

| ID | CALENDAR clock | IV = 1.0 x VIX | No loss stop | Exit IV 1 point lower | Break-even spread multiple |
|---|---:|---:|---:|---:|---:|
| H1 | +831 | +128 | +241 | -378 | 6.3x |
| H2 | +477 | -188 | -831 | -749 | 2.6x |
| H3 IS / OOS | +753 / +298 | +515 / +51 | +584 / +193 | -89 / -553 | 11.4x / 3.0x |
| H4 | +1,919 | -1,683 | -918 | -2,057 | loses at zero spread |
| H5 | -209 | -1,322 | -1,295 | -1,706 | loses at zero spread |
| H6 | +1,580 | +1,322 | +2,108 | +1,497 | 26.4x |

A combined CALENDAR and 1.0 x VIX run was also logged: H1 +740, H2 +365, H3 +707 (OOS +241), H4 +1,437,
H5 -345, H6 -283.

## What this teaches

1. **Option P&L turns on things an index file cannot show.** One volatility point against the buyer erases H1
   and H3. H4 changes sign with the decay clock alone, so it needs real option prices, not a better model.
2. **The random late-day entry earns +117** in-sample, because the model spreads decay evenly while real
   volatility bunches near the close. Part of H3's in-sample figure is this artefact. Its index points are not.
3. **The four real option sessions** put weekly ATM volatility at 0.74 to 0.94 of India VIX (SESSION clock) and
   a Roll-estimated half-spread of Rs 0.42 to 0.59 on premiums of Rs 79 to 151, about 0.4% to 0.55%. That is
   above the 0.25% assumed here, close to the 2x stress. Spread was not what killed these rules.
4. H4's straddle costs about Rs 21,900 at the median and over Rs 30,000 on 15% of its days.

## Limits

- Nothing here covers March 2023 onwards: Tuesday expiry, higher STT in its own time, the closing auction.
- Before February 2019 the weekly option is counterfactual.
- One volatility per minute (scaled VIX), no skew or term structure, no bid/ask, constant 2026 costs.
- The usable-session filter looks at the whole day's completeness. It removed 40 sessions from February 2011:
  missing VIX minutes, short special sessions, exchange halts (including 13 and 23 March 2020) and the
  5 October 2012 flash crash. That could flatter or hurt any rule that trades through halts.
- H1's out-of-sample window stays unopened, as registered.

## Next test

[NA1](EDGE_NA1_PROTOCOL.md): H1's rule, frozen, on the owner's 2022-2026 index data and then on real expired
option prints. The code is `research/edge_dec23/na1.py`, tested on synthetic fixtures only.

## Reproduce

```
git clone --filter=blob:none https://github.com/aeron7/nifty-banknifty-intraday-data <checkout>
python -m research.edge_dec23.data <checkout> <index_1m.npz>
python -m research.edge_dec23.calibrate <checkout> <index_1m.npz>
python -m research.edge_dec23.run <index_1m.npz> <results folder>
python -m research.edge_dec23.run <index_1m.npz> <results folder> --oos H3
```

SHA-256 of the built `index_1m.npz`: `1fdee668381171d9f401b92c34a97d1a7d8753d4e0e5878894edf5d66f200295`.
Hash of all per-file hashes: NIFTY `71ee438a...`, INDIAVIX `fc1cb69f...`, BANKNIFTY `80a9cd0d...`,
NIFTY_F1 `73ed32e8...` (printed in full by `data.py`).
