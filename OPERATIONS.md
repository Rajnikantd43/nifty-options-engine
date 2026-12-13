# Operating the NIFTY paper analyzer

For the latest operational safeguards and unresolved acceptance gates, see
[PRODUCTION_READINESS.md](PRODUCTION_READINESS.md). Older verification notes
below describe earlier stages of the October 8 session.

This build receives real data and can send real notifications. Every position is
simulated; `ENABLE_LIVE_TRADING=True` is rejected and there are no execution APIs.

## Verification status

All 716 offline tests passed. On 2026-10-08, browser OAuth renewed the local token
and the read-only live dry run passed: 216 option contracts, 108 strikes,
broker lot size 65, and 1,013 warm-up five-minute candles. The V3 feed connected
for a bounded two-cycle console-only paper session, which stopped cleanly.
At 12:35 IST it returned NO_TRADE; at 12:40 it returned BUY_PUT_ALERT for
22,300 PE, expiry October 13. The simulated 325-unit position opened at 157.70
and immediately closed on test shutdown at 157.40: -97.50 before fees/taxes.
Replay reproduced both candle decisions. The live test exposed a closed-position
alert display bug (zero quantity/P&L); the formatter now shows original size and
realised total P&L, with regression coverage. Remote notification delivery
remains unverified. These checks do not establish trading performance.

## Local configuration

Latest integration check (2026-10-08, 13:04 IST): Gmail SMTP accepted the test
email and the Upstox dry run passed. OpenAI returned HTTP 429 with
`credit_balance_exhausted` / `insufficient_quota`. The key is stored locally,
but AI remains disabled pending API billing credit and successful verification.
The combined AI/email live session has not started.

OpenAI/email setup added on October 8: install `requirements-ai.txt`, set
`AI_PROVIDER=openai`, `AI_MODEL=gpt-4.1-mini`, and enter `OPENAI_API_KEY` locally.
`main.py setup-ai --token` accepts hidden key input, verifies a structured response,
and enables AI after success. Enter Gmail's app password as `SMTP_PASSWORD` or
use `main.py setup-alerts --token`; this sends a real test email to configured
recipients. Both external checks must succeed before calling this integration
verified. The SDK retries are disabled so a review does not silently multiply
requests beyond the configured call budget.

Edit `.env` locally; never paste its contents into chat or commit it.
Process environment variables take precedence over `.env`.

- Upstox: `UPSTOX_ACCESS_TOKEN`, or OAuth via `UPSTOX_API_KEY`,
  `UPSTOX_API_SECRET`, `UPSTOX_REDIRECT_URI` and the login command.
- Safety: `ENABLE_LIVE_TRADING=False`.
- Email: `ALERT_CHANNEL=console,email`, `SMTP_HOST`, `SMTP_PORT=587`,
  `SMTP_USE_TLS=True`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `EMAIL_FROM`, `EMAIL_TO`.
  Use your provider's SMTP/app-password credentials. The existing email notifier
  uses STARTTLS, not implicit TLS on port 465.
- Telegram alternative: `ALERT_CHANNEL=console,telegram`, `TELEGRAM_BOT_TOKEN`,
  `TELEGRAM_CHAT_ID`. Start a conversation with your bot first.
- Optional AI: leave `AI_ENABLED=False` for deterministic operation. For a
  configured provider, install its optional SDK and set `AI_PROVIDER`, `AI_MODEL`
  and the matching local API-key variable. No AI access is needed for replay.
- Additional exchange closures: `EXCHANGE_HOLIDAYS` accepts comma-separated ISO
  dates. This adds closures; it cannot override an unavailable exchange calendar.
- Other risk/indicator settings and defaults are in `.env.example`.

## Commands (PowerShell in the project folder)

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe main.py
.\.venv\Scripts\python.exe main.py login
.\.venv\Scripts\python.exe main.py login --listen --open-browser --timeout 600
.\.venv\Scripts\python.exe main.py --mode dry-run
```

The plain login command prints the official login URL and accepts the redirected
URL in a hidden terminal prompt. The browser/listener variant opens official
sign-in and captures the callback locally; complete sign-in/OTP yourself and wait
for terminal confirmation that the token was saved. A stale process-level token overrides the new one;
if necessary clear it in that terminal with:

```powershell
Remove-Item Env:UPSTOX_ACCESS_TOKEN -ErrorAction SilentlyContinue
```

Dry-run checks authentication, instrument data, contracts, option chain,
calendar, CSV access, notification configuration and historical warm-up.
It makes read-only broker requests but sends no alerts, starts no feed and
creates no paper positions. Insufficient warm-up now fails the dry run.
It checks notification configuration, not delivery to a remote recipient.

Expected successful dry-run output includes:

```text
Upstox Authentication: OK
Option Contracts:     OK (...)
Live Trading:         DISABLED
INDICATORS_READY=true
Dry run passed. No alerts were sent and no trades were simulated.
```

After successful dry-run, a short supervised market-hours test is:

```powershell
.\.venv\Scripts\python.exe main.py --mode paper-live --max-cycles 2
```

For a complete session:

```powershell
.\.venv\Scripts\python.exe main.py --mode paper-live
```

Paper-live can send email/Telegram entry, exit and summary notifications to the
configured recipients. Start before market open and keep Windows awake. Expect
five-minute closed-candle decision lines with scores, risk decisions and reasons.
`NO_TRADE` and `SIGNAL_BLOCKED` are normal outcomes, not errors.

To explicitly verify your configured remote destination with a real test message:

```powershell
.\.venv\Scripts\python.exe main.py setup-alerts
```

That command **does send a real test notification**; it is separate from dry-run.
Use `setup-alerts --token` only interactively if you want hidden credential input.

## Safe stopping

Press **Ctrl+C** in the running terminal. For a detached session, create the
configured data directory's `STOP` file:

```powershell
New-Item -ItemType File -Path .\data\STOP -Force
```

The scheduler checks it, attempts paper-position closure, flushes completed
candles and writes the report. It never relabels a partial bar as complete.
The OS-held session lock prevents concurrent live processes and releases on crash.
An unknown/corrupt recovery record blocks startup rather than inventing position
state. Preserve the files for investigation; do not delete an active position
record to bypass the block.

## Journals and replay

Daily CSV files appear under `data/YYYY-MM-DD/` (or `DATA_DIR`). Original schemas
remain compatible. New files supplement the original ten journals:

- `position_state.csv`: complete versioned position state, including remaining
  quantity, partial P&L and trailing stop.
- `decision_inputs.csv`: exact market inputs, candle references, non-secret
  strategy/risk settings, broker lot size and recorded AI response.
- `position_updates.csv`: spot/premium observations used between candle decisions.

Warm-up candles are saved as well as live bars. Candle appends are deduplicated
across restarts. Chain CSV rows are limited to the configured ATM neighborhood.
Credentials and notification destinations are excluded from replay input records.

```powershell
.\.venv\Scripts\python.exe main.py report --date 2026-09-29
.\.venv\Scripts\python.exe main.py replay --date 2026-09-29
```

Replay uses the production analysis/risk/exit engines and makes no broker or AI
calls. New input records preserve original parameters and AI reviews. Between-bar
observations are replayed through the same exit lifecycle. Replay of old sessions
without those records is approximate and reports that limitation. The old
September 29 journal has only one five-minute candle despite 63 signal rows;
missing market information cannot be inferred safely.

## Limits and failure behavior

- HTTP 401: renew the token locally; live checks cannot pass until then.
- Calendar unavailable: new entries are blocked. Configured holidays only add
  closures. Broker feed segment status can also block entries.
- Stale/future primary data or old/unclosed bars: new entries are blocked.
  Stale VIX is excluded; ATR can still provide volatility context.
- Storage failures latch unhealthy for the session, blocking further entries.
  CSV append is flushed, but multiple journal files are not one transaction.
- Price/stop checks run between candles on the scheduler thread. Long REST,
  AI or notification calls can delay checks; this is not an exchange-side stop.
- No usable exit quote: the closure is marked without an exit premium and
  excluded from report P&L statistics, rather than reported as a priced fill.
  Further entries remain blocked, including after restart, until the incomplete
  valuation is resolved.
- Notification retries cannot guarantee exactly-once delivery when a provider
  accepted a message but the response was lost. Local duplicate guards reduce
  repeated setups; they cannot remove this distributed-systems limitation.
- A restart from a legacy open position without complete metadata is blocked.
- CSV journals record observations, not every exchange tick; they cannot
  reproduce unobserved intrasecond paths or recover a lost historical feed.
- Starting mid-candle can leave the first locally formed bar with partial tick
  coverage; prefer starting before market open. This smoke test started at 12:30:39.
- Recorded replay reproduces candle decisions, observed position updates and
  recorded shutdown closures. Its displayed historical daily summary comes
  from the live journal, not a separately reconciled replay P&L.
- Paper fills use ask/bid where available. Fees/taxes and realistic gap/slippage
  modeling remain absent. Strategy weights/heuristics are not calibrated.
- The index's VWAP fallback is a mean typical price, flagged as unweighted.
- One underlying, one expiry, one paper position, one process. Dashboard,
  futures integration and full walk-forward research are outside this plan's
  immediate A–K deliverable.

## Optional Upstox news context

See [NEWS_INTEGRATION.md](NEWS_INTEGRATION.md) for company coverage, freshness
rules, configuration, AI/alert behavior and the read-only diagnostic command.
Enabled locally on 2026-10-08; picked up at the next paper-session start.

Optional delayed GIFT Nifty context is also enabled locally. See
[GIFT_NIFTY_INTEGRATION.md](GIFT_NIFTY_INTEGRATION.md) for quote/candle freshness,
prior-session baseline selection and the read-only diagnostic command.
