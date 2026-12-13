# GIFT Nifty supporting context

Enabled locally on 2026-10-08 with `GIFT_NIFTY_ENABLED=True`. The next scheduled
paper session loads it automatically. A valid daily Upstox token is still needed.
No order placement, extra AI calls or standalone news/market emails are added.

## Inputs and safeguards

- Instrument: `GLOBAL_INDEX|SGX NIFTY`, the Upstox GIFT Nifty proxy. The provider
  documents a 120-second refresh interval; this is delayed context, not a
  tick-level execution feed. Contract-roll adjustments are not available here.
- Separate background worker/session polls quotes and 5-minute intraday candles
  every 120 seconds. Connect/read timeouts are 3/5 seconds, with no redirects or
  immediate retries. Quote/candle requests do not block position monitoring.
- Reject invalid/future quote timestamps and nonpositive/nonfinite prices.
  Both quote age and observation age must be at most 300 seconds. API errors
  remove usable quote evidence; stale data is not presented as current.
- Recent momentum uses four consecutive closed 5-minute candle closes spanning
  15 minutes. Bar ends must precede fetch time by at least 120 seconds; the newest
  end must be no more than 600 seconds old at analysis. Forming, malformed and
  conflicting duplicate bars are excluded; gaps mean unavailable momentum.
- Prior Indian session date is selected from closed NSE warmup bars, not guessed
  from weekdays. Fetch that date's GIFT 5-minute history and use only the candle
  ending exactly at the configured Indian market close (normally 15:30 IST).
  Missing exact baseline means unavailable comparison. It is not substituted
  with the GIFT daily settlement or the Nifty spot close.
- The same-instrument baseline shows movement since the prior Indian close.
  Before market open this supplies overnight context; during the day it includes
  intraday movement too. It is NOT an estimate of the Nifty opening gap.
- Nifty agreement/divergence is calculated only when closed Nifty candles are
  available for exactly the same start/end points as the GIFT momentum window.
  The standalone probe has no Nifty candles, so alignment is unavailable there.

## Integration and scope

`gift_context` enters the existing AI review, with independent status and
timestamps for every measure. AI cannot turn GIFT direction into a new candidate
or bypass deterministic risk checks. Missing data stays unknown. This is optional
context and does not by itself halt all paper entries when unavailable.

The exact context is recorded in `decision_inputs.csv` and replayed offline.
Old journals remain compatible. The runtime heartbeat includes the latest
context; entry alerts show quote time and available movement measures.
The worker starts after historical warmup, so the normal 09:05 scheduled startup
can gather premarket context; existing AI decision timing remains unchanged.
This does not add an overnight-running service or a separate premarket email.

## Verification

```powershell
.\.venv\Scripts\python.exe scripts\check_gift_nifty.py --reference-day 2026-10-07
```

Use a verified prior Indian trading date; omit the argument for a quote/momentum
check without the reference comparison. The script writes a credential-free
report at `data/api_checks/gift_nifty_integration.json`. No AI/email/order calls.
Exit 0 means the quote is usable; individual submetrics can still be unavailable.

Live check on 2026-10-08 at 22:55 IST verified quote, intraday candles and an exact
2026-10-07 15:30 baseline. Quote age was 67.5 seconds. Sample recent movement was
UP and since-reference movement DOWN; neither establishes a profitable signal.
Tests cover malformed/future/stale inputs, missing baselines, discontinuous bars,
matching Nifty windows, worker responsiveness, outage recovery and replay.
Full market-hours observation and predictive-value evaluation remain pending.

Official references:
- https://upstox.com/developer/api-documentation/announcements/global-instruments/
- https://upstox.com/developer/api-documentation/get-full-market-quote/
