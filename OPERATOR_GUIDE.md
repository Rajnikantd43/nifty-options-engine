# NIFTY 50 options analyzer

Daily 09:05 IST Windows scheduling and prior-session AI context are configured;
see [DAILY_SCHEDULE.md](DAILY_SCHEDULE.md) for token renewal and host requirements.
Latest full regression run: **731 tests passed**.

Latest operational audit: [PRODUCTION_READINESS.md](PRODUCTION_READINESS.md).
728 tests pass; required AI/email gates, persistent AI usage and runtime heartbeat
are implemented. Unattended production acceptance is not yet complete.

Current hardening status (2026-10-08): see [OPERATIONS.md](OPERATIONS.md) for
verified commands and limitations, and [OPERATIONS.md](OPERATIONS.md) for the
audit/change record. All 716 offline tests passed; Upstox authentication was
renewed, the read-only dry run passed, and a two-cycle V3 live-data paper session
completed with matching candle decisions on offline replay.

Automated NIFTY 50 options market analysis, alerting and **paper** trading for
Python 3.11+ on Windows. Every five minutes, on a closed candle, the system
independently evaluates the market and produces one of:

`BUY_CALL_ALERT` · `BUY_PUT_ALERT` · `NO_TRADE` · `HOLD` · `EXIT_ALERT`
(plus `SIGNAL_BLOCKED` when the risk engine refuses a candidate)

## This build cannot place an order

`ENABLE_LIVE_TRADING=False`, and configuration *rejects* `True` — but more
importantly the order-placement code does not exist. `UpstoxClient` implements
authentication, profile, candles, option contracts, option chain and market
calendar, and nothing else. A test asserts that no order endpoint or SDK order
call appears anywhere in the source tree. Every alert is labelled
`PAPER TRADE ONLY`.

---

## Quick start

```powershell
Set-Location '<path-to-repo>'
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
if (-not (Test-Path .env)) { Copy-Item .env.example .env }

.\.venv\Scripts\python.exe main.py                  # offline config check
.\.venv\Scripts\python.exe -m pytest -q             # offline regression suite
.\.venv\Scripts\python.exe main.py login            # one-time OAuth
.\.venv\Scripts\python.exe main.py --mode dry-run   # validate connectivity
.\.venv\Scripts\python.exe main.py --mode paper-live
```

`tzdata` is a **required** dependency on Windows: there is no system IANA time
zone database, so `ZoneInfo("Asia/Kolkata")` fails without it. The code raises a
clear error rather than silently falling back to UTC, which would shift every
candle boundary by 5h30m.

---

## Commands

| Command | What it does | Network | Alerts | Trades |
| --- | --- | --- | --- | --- |
| `main.py` | Configuration check | No | No | No |
| `main.py login` | Interactive Upstox OAuth | Yes | No | No |
| `main.py check-connection` | Read-only profile verification | Yes | No | No |
| `main.py --mode dry-run` | Validate config, auth, discovery, warm-up | Yes | **No** | No |
| `main.py --mode paper-live` | Live analysis session | Yes | **Yes** | Simulated |
| `main.py replay --date YYYY-MM-DD` | Replay a saved session | No | No | Simulated |
| `main.py report --date YYYY-MM-DD` | Rebuild a daily summary | No | No | No |

Useful flags: `--verbose` (print each replay cycle), `--max-cycles N` (stop after
N analysis cycles — for a short live smoke test).

---

## Architecture

```
UPSTOX LIVE DATA (Market Data Feed V3, protobuf over wss)
        |                                REST: option chain, candles, calendar
        v
DATA NORMALIZATION          app/market_data/normalize.py
        v
CANDLE ENGINE               app/market_data/candle_builder.py
        v
MARKET STATE                app/market_data/market_state.py
        |
        +-------------------------+
        v                         v
TECHNICAL ENGINE            OPTION ENGINE
app/indicators/*            app/options/*
        +-----------+-------------+
                    v
            MARKET REGIME         app/analysis/regime.py
                    v
        DETERMINISTIC ENGINE      app/analysis/{evidence,signal_engine}.py
                    v
            AI ANALYZER           app/analysis/ai_analyzer.py   (optional)
                    v
            RISK ENGINE           app/risk/risk_engine.py       (final authority)
                    v
        CONTRACT SELECTOR         app/options/contract_selector.py
                    v
            ALERT MANAGER         app/alerts/manager.py
                    v
        PAPER POSITION STATE      app/positions/paper_position.py
                    v
            EXIT MONITOR          app/positions/exit_engine.py
                    v
            TRADE JOURNAL         app/storage/journal.py
                    v
        DAILY PERFORMANCE         app/reports/daily_report.py
```

The AI layer never sees a tick. High-frequency work happens locally; the model
receives a compact `MarketSnapshot` JSON summary.

`app/engine/analysis_engine.py` is the **single** implementation of the
strategy. Live analysis and replay both call `AnalysisEngine.run_cycle()`, so a
backtest cannot diverge from what ran in the market.

### Module map

```
app/
  broker/       auth.py, upstox.py, websocket_feed.py, proto_decode.py
  market_data/  models.py, normalize.py, candle_builder.py, market_state.py,
                historical_loader.py, data_health.py, session.py
  indicators/   technical.py, structure.py, levels.py
  options/      contracts.py, option_chain.py, option_metrics.py,
                contract_selector.py
  analysis/     regime.py, evidence.py, signal_engine.py, ai_analyzer.py
  risk/         risk_engine.py
  positions/    paper_position.py, exit_engine.py
  alerts/       base.py, console.py, telegram.py, email.py, formatter.py,
                manager.py
  storage/      csv_store.py, journal.py
  scheduler/    market_scheduler.py
  reports/      daily_report.py
  replay/       replay_engine.py
  engine/       analysis_engine.py, runner.py
  config/       settings.py
  utils/        logging.py, time_utils.py
```

Two files keep their original Phase-2 names rather than the names in the target
layout, because they were already working and tested: `broker/auth.py` is
`upstox_auth.py`, and `broker/upstox.py` is `upstox_client.py`. See
`EXISTING_ARCHITECTURE.md`.

---

## Upstox API surface

Reviewed against the official documentation on 2026-10-08. **Market Data Feed
V2 is discontinued and is not implemented.**

| Purpose | Endpoint |
| --- | --- |
| OAuth dialog | `GET /v2/login/authorization/dialog` |
| Token exchange | `POST /v2/login/authorization/token` |
| Profile | `GET /v2/user/profile` |
| Feed authorize (V3) | `GET /v3/feed/market-data-feed/authorize` |
| Feed (V3) | `wss://…/market-data-feeder/v3/…` — **binary** frames, protobuf |
| Historical candles | `GET /v3/historical-candle/{key}/{unit}/{interval}/{to}/{from}` |
| Intraday candles | `GET /v3/historical-candle/intraday/{key}/{unit}/{interval}` |
| Option chain | `GET /v2/option/chain?instrument_key=&expiry_date=` |
| Option contracts | `GET /v2/option/contract?instrument_key=` |
| Holidays | `GET /v2/market/holidays` |
| Timings | `GET /v2/market/timings/{date}` |

Subscription mode used: `full` for the index, India VIX and monitored options.
Options need price and depth as well as Greeks for between-candle monitoring.
Obsolete strike subscriptions are removed; an active contract stays subscribed.

### Protobuf decoding

`app/broker/proto_decode.py` is a small schema-driven decoder for the wire
format, transcribed field-for-field from
`assets.upstox.com/feed/market-data-feed/v3/MarketDataFeed.proto`.

Why not generated code: no `protoc` build step (the most common Windows setup
failure), no generated-code/runtime version skew, and — the real reason —
**absent fields stay absent**. Generated proto3 classes return `0.0` for an
unset double, which is indistinguishable from a genuine zero. This system must
never fabricate a price, OI or IV, so decoded messages are plain dicts
containing only the fields actually on the wire.

---

## Two data facts that shape the strategy

**1. NSE indices publish no traded volume.** NIFTY 50 and India VIX are indices,
not instruments. The V3 `IndexFullFeed` message has no volume field at all. So:

- `Tick.volume_today` is `None` for indices, never `0`.
- A true volume-weighted VWAP is impossible for the primary instrument.
  `vwap()` returns the running mean of the typical price and reports
  `vwap_volume_weighted=False`; alerts print `VWAP*` with a footnote.
- `relative_volume` is `None`, and the volume evidence category records
  "no traded volume is published for this instrument" rather than silently
  vanishing.

Reporting `0` here would quietly poison VWAP and every volume-confirmation rule.

**2. Lot economics bound the minimum capital.** The configured fallback is 75
units; live sizing uses the lot size discovered from the broker. As an example, an
ATM option stopped out around one ATR loses roughly ₹25–45 per unit, so a single
lot risks about ₹2,000–3,400. At `MAX_RISK_PER_TRADE_PERCENT=1.0`, capital below
roughly ₹3,40,000 cannot afford even one lot and **every** signal is blocked as
unaffordable. `PAPER_CAPITAL` therefore defaults to ₹5,00,000. Lower it only
alongside a higher risk percentage.

---

## No look-ahead bias

A decision at 10:05 may use only information available at or before 10:05. This
is enforced structurally, not by convention:

- `Candle.closed` is explicit. A bar closes only when wall-clock time passes its
  end boundary, so the 09:15–09:20 bar is never evaluated before 09:20.
- A closed candle is **immutable**. A late tick belonging to a sealed bucket is
  counted (`late_ticks`) and discarded, never merged — merging would retroactively
  change a bar that may already have produced an alert.
- Gaps are **never** filled with synthetic bars.
- `CandleBuilder.seed()` refuses any historical bar at or after the forming
  bucket; `load_intraday()` drops the final bar, which is the one still forming.
- Swing pivots require `lookback` bars to have closed *after* the pivot.
- In replay, each cycle sees only `candles[:index+1]`, and the option chain used
  is the newest read **at or before** that cycle's close time.

---

## Evidence, confidence and honesty

`bullish_score` and `bearish_score` are **sums of configured weights**, not
probabilities. A score of 7 against 2 means "seven weight-units one way, two the
other". There is no code path anywhere that converts a score to a percentage.

`confidence` (`LOW`/`MODERATE`/`HIGH`) describes the **strength and consistency
of the evidence**, not the probability of profit. Alerts say so explicitly.

The daily report states its sample size beside every ratio, reports
`profit_factor` as `n/a` rather than infinity when there were no losses, and
appends: *"These figures describe ONE simulated session. They do not establish
that this strategy is profitable, and no edge should be inferred from them."*

**None of the thresholds in this system have been statistically validated.**
They are starting points. The CSV journal exists precisely so they can be tested.

### PCR is not a direction

A high put-call ratio is often read as bullish, but it is equally consistent with
heavy protective put buying in a falling market. `pcr_oi` is computed and stored,
and it only ever *reinforces* a direction that OI **additions** already point to.
A test asserts that PCR alone produces `NEUTRAL`.

### OI interpretation

The four textbook price/OI combinations are implemented explicitly and named
(`LONG_BUILDUP`, `SHORT_BUILDUP`, `SHORT_COVERING`, `LONG_UNWINDING`) so an
audit can see which rule fired. For an option leg the reading inverts relative
to the underlying: rising call OI with a falling call premium is call *writing*,
which is bearish for the index. Whether these readings hold on any given day is
an empirical question this system records data to answer, not an assumption it
acts on blindly.

---

## Entry plans: invalidation vs stop

These are deliberately different things.

- **Invalidation** is structural — the swing level or support/resistance whose
  breach means the thesis was wrong. It is never an ATR offset. The plan picks
  the closest level between `0.4` and `3.0` ATR from spot: nearer than that is
  inside the bar's own noise, further is too loose to anchor a stop.
- **Stop** is where the paper position is cut: the *tighter* of the structural
  level and `STOP_ATR_MULTIPLE × ATR`. When the structural level is far away
  (price at a swing high, say) the ATR cap applies and the plan records
  "risk capped at 1.20 ATR; the structural invalidation at X is further away".

Being stopped before the thesis is formally invalidated bounds loss per trade;
the exit engine still exits separately on `STRUCTURE_INVALIDATED` if the level
does break. If no defensible invalidation exists, the answer is `NO_TRADE`.

Targets are capped at obstacles the system has already identified — but only at
levels weighing ≥ 2.0. A bare round number is too weak to override an
ATR-derived target; a previous-day extreme or an OI wall is not.

---

## Risk engine has absolute authority

It runs **after** the AI layer and its verdict is final. Nothing downstream can
re-approve what it blocked, and every rejection names its exact cause.

| Variable | Default | Meaning |
| --- | --- | --- |
| `PAPER_CAPITAL` | 500000 | Simulated capital |
| `MAX_RISK_PER_TRADE_PERCENT` | 1.0 | Per-trade risk budget |
| `MAX_DAILY_LOSS_PERCENT` | 3.0 | Session stop |
| `MAX_TRADES_PER_DAY` | 4 | Hard count |
| `MAX_CONSECUTIVE_LOSSES` | 2 | Streak stop |
| `COOLDOWN_AFTER_LOSS_MINUTES` | 20 | Pause after a loss |
| `MIN_REWARD_RISK` | 1.5 | Minimum reward/risk |
| `NEW_ENTRY_START_TIME` | 09:30 | No entries before |
| `NEW_ENTRY_CUTOFF_TIME` | 14:45 | No entries after |
| `MANDATORY_EXIT_TIME` | 15:10 | Forced close; nothing overrides |
| `MAX_ACCEPTABLE_SPREAD_PERCENT` | 1.5 | Liquidity gate |
| `MIN_OPTION_OI` / `MIN_OPTION_VOLUME` | 50000 / 1000 | Liquidity floors |

Configuration cross-validates: `MARKET_OPEN ≤ NEW_ENTRY_START ≤
NEW_ENTRY_CUTOFF ≤ MANDATORY_EXIT ≤ MARKET_CLOSE`, `EMA_FAST < EMA_MID <
EMA_SLOW`, `MACD_FAST < MACD_SLOW`, `60 % ANALYSIS_INTERVAL_MINUTES == 0`,
`VIX_LOW < VIX_HIGH < VIX_EXTREME`, and more. An inconsistent `.env` fails at
startup with the variable named — never its value.

---

## AI layer (optional, off by default)

The application runs, analyses and alerts fully with AI disabled.

- **Secondary only.** It can veto a candidate or add context. It can **never**
  create a setup the deterministic layer rejected — `ai_analyzer.apply()`
  enforces that asymmetry, and a test asserts it.
- **Cannot override risk.** It runs before the risk engine and never touches it.
- **No invented numbers.** The response schema has no numeric fields at all —
  only a decision enum, a confidence enum and lists of strings. A free-text
  reason quoting a figure not present in the outbound payload is dropped.
- **Fails closed.** Timeout, transport error, malformed JSON, unknown enum value
  or missing key all produce `NO_TRADE`. No provider exception escapes.
- **Provider-agnostic.** Anthropic and OpenAI adapters are lazily imported, so
  neither package is required.
- **Budgeted.** Called only on a candidate or a regime transition, capped by
  `AI_MAX_CALLS_PER_DAY`, and disabled after three consecutive failures.

To enable: set `AI_ENABLED=True`, `AI_PROVIDER=anthropic`, `ANTHROPIC_API_KEY`,
and `pip install anthropic`.

---

## Notifications

`ALERT_CHANNEL=console` (default), `telegram`, `email`, or a comma-separated
combination. **Console is always active** so one channel can never fail
completely. A notification failure never interrupts market analysis: every
channel retries three times with backoff, returns a `DeliveryResult` instead of
raising, and reports its own health.

### Telegram

1. Message [@BotFather](https://t.me/BotFather), send `/newbot`, follow the
   prompts, and copy the token it gives you.
2. Send any message to your new bot, then open
   `https://api.telegram.org/bot<TOKEN>/getUpdates` and read `result[0].message.chat.id`.
3. In `.env`:
   ```
   ALERT_CHANNEL=console,telegram
   TELEGRAM_BOT_TOKEN=<token>
   TELEGRAM_CHAT_ID=<chat id>
   ```

The bot token appears in the request URL, so only response status is ever
logged, and the logging filter rewrites `/bot<token>` patterns as a backstop.

### Email (Gmail example)

1. Enable 2-factor authentication, then create an **App Password**
   (Google Account → Security → App passwords). Your normal password will not work.
2. In `.env`:
   ```
   ALERT_CHANNEL=console,email
   SMTP_HOST=smtp.gmail.com
   SMTP_PORT=587
   SMTP_USERNAME=you@gmail.com
   SMTP_PASSWORD=<16-character app password>
   SMTP_USE_TLS=True
   EMAIL_FROM=you@gmail.com
   EMAIL_TO=you@gmail.com
   ```

---

## CSV storage

No database. Files land in `data/YYYY-MM-DD/`:

| File | Contents |
| --- | --- |
| `candles_1m.csv` | 1-minute bars |
| `candles_5m.csv` | Analysis-interval bars |
| `option_chain.csv` | ATM neighbourhood, one row per strike per read |
| `market_snapshots.csv` | Every input to every decision (65 columns) |
| `signals.csv` | Scores, candidate, AI verdict, risk verdict, plan, alert sent |
| `ai_decisions.csv` | AI request outcomes and latency |
| `alerts.csv` | Per-channel delivery status |
| `paper_trades.csv` | Position lifecycle, entry to exit |
| `system_events.csv` | Operational events |
| `performance.csv` | Daily summary row |

Durability: headers are declared once as constants and created with `open(...,"x")`
so a race cannot write two of them; every row is flushed and `fsync`ed; a file
whose header does not match the current schema is **refused** rather than
appended to with misaligned columns; and a write failure returns `False` instead
of raising, so a full disk degrades persistence without stopping analysis.

`None` is written as an empty cell, never `0` — a missing IV and an IV of zero
must not look the same. Every timestamp carries `+05:30`.

### Answering "why did it send a PUT alert at 11:35?"

Open `market_snapshots.csv` at 11:35 for every input the decision saw, and
`signals.csv` at 11:35 for the scores, the individual supporting and conflicting
evidence, the nearest support and resistance, the selected contract, the full
plan, and the risk verdict with its reasons. No guessing required.

---

## Health, freshness and restart recovery

`SYSTEM_HEALTH` is `HEALTHY` / `DEGRADED` / `UNHEALTHY`. If a blocking reason
exists, **no new signal may be generated** — the signal engine consults it as a
hard gate.

Blocking: feed `DISCONNECTED`/`RECONNECTING`/`STALE`, `NIFTY_STALE`,
`OPTION_CHAIN_STALE`, indicators not ready, no closed candle, disk not writable.
Degrading but not blocking: `VIX_STALE` (volatility falls back to ATR, and says
so) and an unhealthy remote alert channel.

Staleness is treated as distinct from disconnection, because a connected socket
that has stopped delivering ticks looks healthy while its prices go quietly out
of date.

On restart mid-session the system reads today's CSVs and restores the last
analysis point, the last alert's direction and strike (so the duplicate guard
survives), the day's risk counters including a loss streak, and any open paper
position. A candle already journalled is not reprocessed.

## Duplicate alert protection

Three layers, because re-sending the same CALL alert every five minutes is the
fastest way to make a real alert unreadable:

1. **Signal state machine** — `FLAT` / `CALL_WATCH` / `PUT_WATCH` /
   `CALL_ACTIVE` / `PUT_ACTIVE` / `COOLDOWN`. While a position is active, entry
   alerts are suppressed entirely; the job becomes monitoring.
2. **Materiality** — an unchanged setup is not re-alerted. A direction change, a
   confidence change or a meaningful score move is.
3. **Minimum re-alert interval** — 15 minutes, so even a genuinely changing
   setup cannot burst.

Exit alerts are never suppressed.

---

## Scheduling

`sleep(300)` is deliberately not used: it accumulates drift, because the loop's
own work is added to every interval. The scheduler computes the next absolute
boundary from the clock, so a cycle always fires shortly after :00 :05 :10
however long the previous one took. A 2-second settle delay lets in-flight ticks
land before the bar is sealed.

Session states: `STARTING` → `WAITING_FOR_MARKET` → `MARKET_OPEN` →
`MARKET_CLOSED` → `SHUTTING_DOWN`. The app can be launched before the open and
left running. A weekday is not assumed tradeable: holidays come from
`/v2/market/holidays` and timings from `/v2/market/timings/{date}`, cached for
the day, with a documented fallback to configured times that says which source
it used.

---

## Expected console output

```
========================================
NIFTY OPTIONS ANALYZER
========================================

Upstox Authentication: OK
NIFTY Instrument:      OK
India VIX:             OK
Option Contracts:      OK (expiry 2026-10-01)
Option Chain:          OK (11 strikes)
Market Calendar:       OK
CSV Storage:           OK (...\data\2026-09-28)
Alert Channel:         console=OK, telegram=OK
AI Analyzer:           DISABLED
Live Trading:          DISABLED
Market Feed:           CONNECTING

Mode:
PAPER ANALYSIS - real data, real alerts, SIMULATED trades, NO real orders

========================================
Press Ctrl+C to stop cleanly.

09:20 | NIFTY 24,870 | 5M CLOSED | TRENDING_UP | HH_HL
09:20 | CALL 7.0 | PUT 2.0
09:20 | RISK PASS
09:20 | BUY_CALL_ALERT
10:35 | NIFTY 24,815 | 5M CLOSED | RANGE | RANGE
10:35 | CALL 3.0 | PUT 3.0
10:35 | NO_TRADE
```

Followed by the full alert block (see §30-31 layouts in `app/alerts/formatter.py`).

---

## Stopping safely

Press **Ctrl+C** once. `SIGINT`/`SIGTERM`/`SIGBREAK` are handled, and shutdown
seals the forming candle to CSV, force-closes any open paper position with an
`END_OF_DAY_EXIT` alert, stops the feed thread cleanly, writes the daily summary
to `performance.csv`, sends it to the alert channels, and closes sessions. Every
step is individually exception-guarded, so one failure cannot skip the rest.

Killing the process (`taskkill /F`) is safe for data — CSV rows are flushed and
`fsync`ed — but skips the summary and leaves the position marked `OPEN`, which
restart recovery will re-adopt.

---

## Testing

```powershell
.\.venv\Scripts\python.exe -m pytest -q          # 604 tests, ~6s
.\.venv\Scripts\python.exe -m pytest -q tests/test_candles.py -v
```

**No test requires market access.** Upstox is mocked, the WebSocket is never
opened, notifiers use injected transports, and the scheduler runs on an injected
clock so nothing waits on real time.

Coverage includes candle building and 5-minute alignment, look-ahead prevention,
EMA/RSI/MACD/ATR/VWAP against hand-computed reference values, swing detection,
market structure, ATM selection, expiry discovery, PCR, OI change, option
support/resistance, regime detection, evidence scoring, all three decisions,
contract selection, risk blocking, duplicate alerts, every exit condition, CSV
writing, restart recovery, stale data, market sessions, protobuf decoding, AI
schema validation, replay determinism, and the safety invariants above.

`tests/test_safety.py` asserts the properties most easily broken by a future
edit: no order-placement code, no Market Data Feed V2, no hard-coded expiry
literals, no credential-shaped literals in source, secret redaction through to
the log file, and `.gitignore` coverage.

---

## Security

- All credentials come from environment variables. `.env` is git-ignored;
  `.env.example` contains placeholders only, and a test enforces that.
- Credential fields are `field(repr=False)`, so `repr(settings)` cannot leak them.
- `dotenv_values(..., interpolate=False)` keeps `$` in a secret literal.
- A `RedactingFilter` is installed on **every** log handler. This matters
  concretely: the V3 feed URL embeds a single-use `code` query parameter, and one
  careless `%s` would persist it to disk. Bearer tokens, `code=`,
  `client_secret=`, `/bot<token>` and known secret values are all rewritten.
- `BrokerError` messages never contain a response body or credential material.
- Requests use `timeout=(5, 20)` and `allow_redirects=False`, so credentials are
  never replayed to a redirect target.
- OAuth uses a 128-bit `state` compared with `secrets.compare_digest`, validates
  the callback destination, and reads the callback through `getpass` so the code
  never enters terminal scrollback or shell history.
- Single-use authorization codes are never retried.

**If a secret has ever been pasted into a chat, an issue, a screenshot or a log,
rotate it.** Regenerate at <https://account.upstox.com/developer/apps> and update
`.env`. No code change can undo that exposure.

---

## Troubleshooting

- **`ZoneInfoNotFoundError` / tz error** — `pip install -r requirements.txt`
  (needs `tzdata` on Windows).
- **`Set UPSTOX_ACCESS_TOKEN`** — run `main.py login`, or paste a token into
  `.env`. Tokens expire at the next 03:30 IST boundary; there is no auto-refresh,
  and an expired token surfaces as a clear startup failure.
- **A terminal variable overrides `.env`** — clear a stale one with
  `Remove-Item Env:UPSTOX_ACCESS_TOKEN -ErrorAction SilentlyContinue`.
- **Login rejected / state mismatch** — verify key, secret and the exact
  registered redirect URI; start a fresh login and paste the callback from that
  same session. With `http://127.0.0.1:5000/callback` registered and no local
  server running, the browser shows a connection error — that is expected; copy
  the address bar, which contains `code` and `state`.
- **`INDICATORS_READY=false`** — warm-up needs 100 five-minute bars, which is
  more than one session. Check the historical endpoint is reachable; the system
  correctly refuses to signal until it has them.
- **Every signal `SIGNAL_BLOCKED` as unaffordable** — see the lot-economics note
  above; raise `PAPER_CAPITAL` or `MAX_RISK_PER_TRADE_PERCENT`.
- **VS Code says a package is missing** — run *Python: Select Interpreter* and
  pick `.venv\Scripts\python.exe`.
- **OneDrive file lock** — close processes holding files under the folder and
  retry; consider excluding `data/` and `logs/` from sync.

---

## Known limitations

1. **Nothing here is statistically validated.** Every threshold, weight and
   multiple is a starting point. Treat the CSV journal as the instrument for
   testing them, not as evidence that they work.
2. **Paper fills are modelled, not real.** Entries assume the ask, exits assume
   the bid. Brokerage, STT, exchange charges, GST and genuine slippage are all
   excluded, and real slippage in fast markets exceeds the modelled spread.
3. **Between-candle monitoring is sampled.** Fresh spot and option quotes drive
   hard-stop/target checks during scheduler waits. Blocking API/notification
   calls can delay these checks; this is not an exchange-side stop guarantee.
4. **Partial exits are approximated.** A single-lot position cannot be halved,
   so a partial exit becomes a full exit.
5. **VWAP is not volume-weighted for the index** (see above).
6. **Greeks are Upstox's**, including its implied-volatility model. They are not
   recomputed or validated locally.
7. **One expiry at a time.** Calendar and diagonal structures are out of scope.
8. **No intraday token refresh.** A token expiring at 03:30 IST is fine for a
   single session but the app must be restarted daily after re-authentication.
9. **Single process, single instrument.** No multi-symbol or multi-account
   support. An OS-held lock prevents concurrent live sessions.
10. **Replay is not a full backtest.** New sessions retain exact cycle inputs,
    settings, AI reviews and observed between-candle position updates. They
    cannot reconstruct unobserved ticks. Older sessions lack some of these
    records and are explicitly marked approximate.
11. **The scheduler assumes the machine stays awake.** Sleep or hibernation is
    detected and logged as a missed boundary, but those cycles are gone.
12. **Holiday data depends on Upstox.** Unverified sessions now block entries.
    `EXCHANGE_HOLIDAYS` can add explicit closures. Feed segment status is also
    checked before new entries.
