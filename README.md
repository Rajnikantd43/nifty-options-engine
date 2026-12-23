# NIFTY 50 Options Trading Engine & Research Lab

[![tests](https://github.com/Rajnikantd43/nifty-options-engine/actions/workflows/tests.yml/badge.svg)](https://github.com/Rajnikantd43/nifty-options-engine/actions/workflows/tests.yml)
![python](https://img.shields.io/badge/python-3.11-blue)
![platform](https://img.shields.io/badge/platform-Windows-lightgrey)
![status](https://img.shields.io/badge/status-experimental%20research-orange)
[![license](https://img.shields.io/badge/license-MIT-green)](LICENSE)

An event-driven Python system for NIFTY 50 index options on the National Stock Exchange of India (NSE). It covers:
- a real-time market-data pipeline;
- a rule-based signal and risk engine;
- paper (simulated) execution, with a separately guarded broker-order layer;
- a research lab that tests, with pre-registered statistics, whether any strategy has an edge after transaction costs.

> [!IMPORTANT]
> **This is an experimental research platform, not a trading product.**
> - It runs in **paper mode** by default: decisions use live market data, and trades are simulated.
> - **No strategy in this repository has shown a statistically reliable profit after costs** (see [Research results](#research-results)).
> - Nothing here is investment advice. Trading derivatives carries a substantial risk of loss.

---

## Contents
- [What it does](#what-it-does)
- [Architecture](#architecture)
- [Installation](#installation)
- [Running](#running)
- [Tests](#tests)
- [Engineering design decisions and trade-offs](#engineering-design-decisions-and-trade-offs)
- [Research results](#research-results)
- [Security and data handling](#security-and-data-handling)
- [Repository layout](#repository-layout)
- [Licence](#licence)
- [Disclaimer](#disclaimer)

## What it does

Every five minutes during market hours (09:15–15:30 IST), on a **closed** candle, the engine produces one decision: `BUY_CALL_ALERT`, `BUY_PUT_ALERT`, `NO_TRADE`, `HOLD` or `EXIT_ALERT`.

| Area | Implementation |
|---|---|
| Market data | Upstox V3 WebSocket feed (protobuf decoding), REST fallback, 1-minute and 5-minute candle building, option-chain snapshots, India VIX |
| Data quality | Freshness and health gates; a candle-quality gate that blocks entries on bars affected by feed reconnects or missing ticks |
| Analysis | Market structure, regime detection, VWAP, EMA, RSI, MACD and ATR indicators, option-chain evidence, an evidence-weighted signal score |
| AI review (optional) | An Anthropic or OpenAI model reviews a candidate. It can **veto** a trade but never originate one, with a strict response schema and fail-closed configuration |
| Risk | Per-trade risk sizing, day loss and trade limits, entry cut-off and mandatory exit times. The risk engine overrides every other component |
| Positions | Partial exits, trailing stops, a crash-safe position journal, exit obligations that survive restarts |
| Execution | Paper simulation and a dry-run mirror. An optional live layer (`app/live/`) is off unless explicitly enabled; it places exchange-held stop-losses and checks broker positions before each entry |
| Alerts and reports | Email and Telegram through a durable outbox, daily summary, morning brief, live agent dashboard |
| Operations | Windows Task Scheduler jobs, an engine watchdog, a pre-open broker gate, staged hash-verified releases with rollback |
| Research | Option-priced backtests, deterministic replay of recorded sessions, a hypothesis registry, a sequential forward-test evaluator, an adversarial AI critic |

## Architecture

```mermaid
flowchart LR
    subgraph Sources
        WS[Upstox V3 WebSocket<br/>ticks, protobuf]
        REST[Upstox REST<br/>candles, option chain, calendar]
        INTEL[intel/ collector<br/>news, global markets, GIFT Nifty]
    end

    subgraph Engine["Trading engine (app/)"]
        MD[market_data<br/>candles, health,<br/>candle quality, quote log]
        AN[indicators + analysis<br/>structure, regime,<br/>evidence, signal]
        AI[AI reviewer<br/>veto only, optional]
        RISK[risk engine<br/>final authority]
        POS[positions<br/>stops, partial exits]
        EXE[execution<br/>paper / dry-run]
        LIVE[live mirror<br/>off by default]
    end

    subgraph Persistence["Persistence and output"]
        J[(CSV / JSONL journals<br/>atomic writes)]
        OUT[alert outbox<br/>email, Telegram]
        DASH[dashboard and reports]
    end

    subgraph Lab["Research lab (research/)"]
        REPLAY[deterministic replay]
        BT[option-priced backtests]
        FT[forward-test evaluator<br/>pre-registered]
    end

    WS --> MD
    REST --> MD
    INTEL --> AN
    MD --> AN --> AI --> RISK
    AN --> RISK
    RISK --> POS --> EXE
    POS -. PAPER_MODE=false .-> LIVE
    EXE --> J
    POS --> J
    RISK --> OUT
    J --> DASH
    J --> REPLAY --> BT
    J --> FT
```

**Data flow for one cycle:**
1. Ticks build 1-minute and 5-minute candles.
2. When a 5-minute candle closes, the health and quality gates run.
3. Indicators and evidence produce a scored candidate.
4. The optional AI reviewer may veto it.
5. The risk engine accepts or blocks it.
6. The position manager simulates the trade.
7. Every input and decision is written to append-only journals.

Each cycle's complete inputs are recorded, so any past decision can be replayed offline exactly.

## Installation

**Requirements:** Windows 10/11, Python 3.11, and (for live market data only) an [Upstox developer app](https://upstox.com/developer/api-documentation).

```powershell
git clone https://github.com/Rajnikantd43/nifty-options-engine.git
cd nifty-options-engine
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt       # engine only
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt   # + AI SDKs, research and test tools
Copy-Item .env.example .env
```

Then edit `.env`. It is git-ignored and is never committed.
- **Market data:** set `UPSTOX_API_KEY`, `UPSTOX_API_SECRET` and `UPSTOX_REDIRECT_URI` (for example `http://127.0.0.1:5000/callback`).
- **Alerts (optional):** set the `SMTP_*` or `TELEGRAM_*` values.
- **AI review (optional):** set `AI_ENABLED=True` and a provider key.
- **Leave paper mode on:** keep `PAPER_MODE=true` and `ENABLE_LIVE_TRADING=False`.

The test suite needs **no** credentials or network access.

## Running

```powershell
# 1. Sign in to Upstox (opens the browser; the token is saved to .env, never printed)
.\.venv\Scripts\python.exe main.py login --listen --open-browser
.\.venv\Scripts\python.exe main.py check-connection

# 2. Validate configuration and connectivity without sending alerts
.\.venv\Scripts\python.exe main.py run --mode dry-run

# 3. Run a paper session on live market data (simulated trades)
.\.venv\Scripts\python.exe main.py run --mode paper-live

# 4. Offline: replay or report a recorded session
.\.venv\Scripts\python.exe main.py replay --date 2026-12-11
.\.venv\Scripts\python.exe main.py report --date 2026-12-11
```

**Optional setup and scheduling:**
- `main.py setup-alerts` and `main.py setup-ai` configure notifications and the AI reviewer.
- `scripts/install_schedule.ps1` installs the daily Windows Task Scheduler job.

[docs/ORDER_SAFETY_REVIEW.md](docs/ORDER_SAFETY_REVIEW.md) records the latest review of the real-order path, and [docs/DIRECTIONAL_FIXES.md](docs/DIRECTIONAL_FIXES.md) an optional correction to the evidence rules.
[docs/OPERATOR_GUIDE.md](docs/OPERATOR_GUIDE.md) covers every setting. [docs/OPERATIONS.md](docs/OPERATIONS.md) covers day-to-day running.

## Tests

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pytest -q
```

**Latest full run (14 Dec 2026):** `2638 passed, 0 failed, 6 skipped, 16 xfailed` in about 11 minutes.
- **Environment:** Windows 11, Python 3.11.2, pytest 8.4.2
- **Where it ran:** a fresh clone of this repository, in a new virtual environment installed only from `requirements-dev.txt`.
- **Skipped tests:** they need recorded market sessions, which are not published.
- **`xfail` tests:** these are deliberate known-limitation markers.

The same suite runs on every push via **GitHub Actions** (badge above; JUnit report attached to each run). Details are in [docs/TEST_RESULTS.md](docs/TEST_RESULTS.md).

**What is covered (146 test modules, ≈35k lines):**
- **Engine:** candle building and protobuf decoding, indicator maths, signal scoring, the risk rules, partial exits and stop handling.
- **Failures:** crash and restart recovery, journal integrity under Windows file locks, alert-outbox delivery states, watchdog and pre-open gate behaviour.
- **Random broker faults:** whole trades against two simulated brokers that lose replies, reject orders, fill in parts, answer late and outlive a crash of the engine; the engine must never be short, doubled or unprotected.
- **Safety:** paper mode never builds an order client, and no order endpoint is reachable from the gate scripts.
- **Release and research:** release preflight, deploy and rollback; replay determinism; the statistics of the forward-test evaluator, checked against hand calculations.

## Engineering design decisions and trade-offs

| Decision | Why | Trade-off accepted |
|---|---|---|
| **Decide only on closed 5-minute candles** | Removes look-ahead bias and makes every decision reproducible in replay | Reacts up to 5 minutes later than a tick-driven system |
| **Fail closed:** stale data, a bad candle, an unreadable broker state or a misconfigured AI requirement blocks new entries | A missed trade is cheap; a trade on bad data is not | Some valid opportunities are skipped. Blocks are logged and alerted so they are never silent |
| **Exits are never blocked** | An open position must always be closeable, whatever else has failed | Exit logic needs its own retry and intent journal (`exit obligations`) |
| **The risk engine has final authority** over signal and AI | One place enforces limits; no component can bypass them | Signal research must model risk-engine rejections too |
| **AI may veto but never originate a trade** | Keeps a non-deterministic model away from trade creation; the engine still works when the AI is down | Possible upside from AI-generated ideas is given up. A later audit has not shown measurable value from the veto either |
| **Append-only CSV/JSONL journals instead of a database** | Transparent, diffable, easy to audit and replay; no database to run on a laptop | Atomic replace with retries is needed (Windows and OneDrive file locks). Queries are slower; files are partitioned per day |
| **Bounded, non-blocking quote logger** (queue + daemon writer, daily cap, disk reserve) | Diagnostics must never stall the trading loop or fill the disk | Under extreme load, rows are dropped (and counted) rather than delaying the engine |
| **Durable alert outbox with explicit states** | Every important alert is tracked to DELIVERED or EXPIRED; restarts don't lose or duplicate alerts | More moving parts than "send and forget" |
| **The paper engine is the source of truth; the live layer only mirrors it** | One decision path for research, paper and live; broker problems cannot change research data | Live fills can differ from paper fills, so slippage must be measured separately |
| **Staged releases** (manifest with SHA-256, preflight, checkpoint, byte-verified copy, automatic rollback) | Safe updates on a machine that trades during the day, without a deploy server | Releases are manual and only allowed outside market hours |
| **Windows + Task Scheduler on a single machine** | Zero infrastructure cost; it matches the broker's desktop login flow | Sleep, reboots and the daily token renewal are real failure modes, handled by a watchdog and pre-open checks |
| **Pre-registered research with frozen code manifests** | Avoids data-snooping and "tuning until it works" | Research is slower, and most ideas are rejected, which is the intended result |

## Research results

The research lab is designed to **reject** ideas cheaply and honestly:
- Trades are priced on **real option quotes** (bid/ask where available), with full Indian F&O costs: STT, exchange and SEBI fees, GST, stamp duty and brokerage.
- Each hypothesis is **registered before testing**, with a fixed sample and success rule, and an in-sample/out-of-sample split.
- Forward tests use **frozen code fingerprints**, session-clustered standard errors and pre-set futility and pass boundaries.

| Tested on about 2 years of 5-minute NIFTY data | Outcome |
|---|---|
| Technical-signal option buying | Negative after costs |
| Opening range and VWAP rules | No edge after costs |
| Gap and overnight effects | No edge after costs |
| Weekly iron condors | No edge after costs |
| Flow and positioning filters | No edge after costs |
| Entry-timing and filter tweaks | No edge after costs |

Six further buy-only ideas were pre-registered on 23 Dec 2026 and tested on 2011-2023 index minutes with **modelled** option prices: none survived ([docs/EDGE_RESEARCH_DEC23.md](docs/EDGE_RESEARCH_DEC23.md)). The next test is frozen in [docs/EDGE_NA1_PROTOCOL.md](docs/EDGE_NA1_PROTOCOL.md).

**Conclusion:** no strategy showed a statistically reliable edge after costs, so the system remains in paper mode. The forward-test protocol was redesigned with a power analysis: a 40-trade check could not tell a good engine from a bad one, so roughly 600 priced trades are needed. Documenting a *lack* of edge is a valid and intended outcome of this lab.

## Security and data handling

- **No credentials in the repository.**
  - Secrets live only in a local, git-ignored `.env`; `.env.example` contains placeholders.
  - Tokens are never printed, and logs redact OAuth codes and keys (tested).
- **No account or trading data.**
  - Market-data recordings, logs, broker statements, P&L records and research outputs are excluded.
  - Server addresses and personal identifiers in tests are replaced with documentation-range values (for example `203.0.113.x`).
- **Order safety.**
  - `ENABLE_LIVE_TRADING=True` is rejected by configuration, and paper mode never constructs an order client.
  - The optional live layer needs an explicit `PAPER_MODE=false`. It applies hard daily loss and trade limits and halts on any uncertain broker state.

## Repository layout

| Path | Contents |
|---|---|
| `main.py` | CLI entry point: login, check-connection, run, replay, report, setup |
| `app/` | Trading engine: `broker`, `market_data`, `indicators`, `analysis`, `risk`, `positions`, `execution`, `live`, `storage`, `alerts`, `reports`, `replay` |
| `intel/` | A background collector for news, global markets and exchange calendars |
| `research/` | Backtests, replay studies, decision research, strategy factory, the forward-test evaluator |
| `scripts/` | Operations: scheduling, pre-open gate, watchdog, release tool, dashboard |
| `tests/` | The pytest suite |
| `docs/` | Operator guide, operations notes, architecture audit, test results |

**Scale:** about 62k lines of Python, plus about 35k lines of tests.

## Licence

Released under the [MIT License](LICENSE).

## Disclaimer

This software is provided for educational and research purposes only. It is not financial advice and is not a recommendation to trade. Options trading involves substantial risk, and most retail derivatives traders lose money. The author accepts no liability for any use of this code.
