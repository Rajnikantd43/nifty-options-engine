# NIFTY 50 Options Trading Engine & Research Lab

An event-driven trading system for NIFTY 50 index options on the NSE, built in Python. It runs a live market-data pipeline, a rule-based signal engine, risk controls, and paper and broker execution. Around it sits a statistics-first research lab that decides, before any money is risked, whether a strategy has a real edge after costs.

> **Status:** personal project, run daily against live market data since October 2026, mostly in paper mode.
> It is shared as an engineering and research portfolio piece. **It is not investment advice, and nothing here is claimed to be profitable.**

---

## Highlights

- **About 62k lines of Python and 2,700+ automated tests** (pytest; about 35k lines of tests).
- **Real-time data:** an Upstox V3 WebSocket feed (protobuf), with 1-minute and 5-minute candle building, data-health and candle-quality gates, and option-chain snapshots.
- **Decision engine:** market regime and structure detection, an evidence-weighted signal engine, option contract selection, and an optional AI reviewer (Anthropic and OpenAI) with fail-closed configuration.
- **Risk and execution:**
  - per-day loss and trade limits, position-state journaling, and exit obligations that survive crashes;
  - order reconciliation and a pre-open broker gate;
  - a paper/dry-run mode, plus a separately guarded live-order path.
- **Reliability engineering:**
  - atomic, retrying file writes (for Windows and OneDrive file locks);
  - a bounded, non-blocking quote logger with a disk-reserve guard;
  - an engine watchdog, an alert outbox with guaranteed delivery tracking, and session safety markers;
  - staged, hash-verified releases with automatic rollback.
- **Research lab:**
  - Historical backtests that price trades on real option quotes, with transaction costs, in-sample/out-of-sample splits and walk-forward checks.
  - Pre-registered hypotheses, frozen-manifest experiments and multiple-testing control.
  - A sequential forward-test evaluator (FT40-R): session-clustered standard errors, binding futility looks, alpha spending across attempts, and an operating-characteristics simulation.
  - Automated adversarial review of research claims by a second AI model.
- **Operations:**
  - Windows Task Scheduler automation for login, the pre-open gate, the trading session and nightly research jobs;
  - email and Telegram alerts, a morning brief, and a live agent dashboard.

## Architecture

```
            Upstox REST / V3 WebSocket            news, global markets, GIFT Nifty (intel/)
                       │                                         │
              app/broker  ──►  app/market_data  ◄────────────────┘
                               (candles, health, chain, quote log)
                                         │
                               app/indicators + app/analysis
                         (structure, regime, evidence, signal, AI review)
                                         │
                                  app/engine (runner)
                                         │
                    app/risk ──► app/positions ──► app/execution / app/live
                                         │                  (paper / dry-run / guarded live)
                  app/storage (journals) · app/alerts (outbox) · app/reports
                                         │
                research/  ◄── recorded sessions, replay (app/replay), backtests
```

| Folder | What it holds |
|---|---|
| `app/` | The trading engine: broker, market data, indicators, analysis, risk, positions, execution, storage, alerts, reports |
| `intel/` | A background collector for news, global markets and exchange calendars, with source health checks |
| `research/` | The backtesting and statistics lab, the strategy factory, the decision research layer, and the forward-test evaluator |
| `scripts/` | Operational CLIs: scheduling, the pre-open gate, the release tool, the watchdog, the dashboard and reports |
| `tests/` | Unit, integration, replay and regression tests |

## Research approach and an honest result

The lab is built to **reject** ideas cheaply and to avoid fooling itself:

- **Every trade is priced on real option quotes** (bid/ask where available) and charged full Indian F&O costs (STT, exchange, SEBI and GST charges, stamp duty, brokerage).
- **Each hypothesis is registered before it is tested,** with a fixed sample and success rule. The out-of-sample data is used once.
- **Forward tests use a frozen code manifest**, with session-clustered inference and pre-set stop and pass boundaries.

Dozens of hypotheses were tested this way on two years of 5-minute NIFTY data. They included technical signals, opening-range and VWAP rules, gap and overnight effects, iron condors and flow-based filters. **None showed a statistically reliable edge after costs.** The engine is therefore kept in paper mode, and the forward test was redesigned with proper power analysis. Detecting and documenting a lack of edge was the intended function of the research lab.

## Running it

Python 3.11+ on Windows. Market data requires your own Upstox API credentials.

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
copy .env.example .env        # fill in your own keys; .env is git-ignored
.\.venv\Scripts\python.exe -m pytest -q
```

[OPERATOR_GUIDE.md](OPERATOR_GUIDE.md) covers configuration, commands and safety settings. [OPERATIONS.md](OPERATIONS.md) and [DAILY_SCHEDULE.md](DAILY_SCHEDULE.md) cover running it day to day.

## Disclaimer

This is for education and research only. Trading derivatives carries substantial risk of loss. No credentials, account data or trading records are included in this repository.
