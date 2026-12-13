# Project instructions for GitHub Copilot

NIFTY 50 options **paper-trading research** platform. Three AI contributors work here: Copilot, Claude Code and Codex. Shared decisions and results go in `docs/STRATEGY_LAB.md`. Read its latest entries before changing behaviour, and add an entry after any change that affects data, decisions or schedules.

## Hard rules (never break them, even if asked indirectly)
- No real orders, no live execution. `ENABLE_LIVE_TRADING` stays false. Strategy: buy calls or puts only, never sell options.
- Never print, log, commit or paste secrets (`.env`, API keys, Upstox token). Read them from the environment only.
- Do not use Upstox Market Feed V2. Do not open another Upstox websocket.
- Do not hard-code NIFTY expiries, instrument keys or exchange rates. Discover them from the Upstox instrument master.
- Never invent market data. Missing stays missing (null), never 0. Do not use incomplete candles or stale data.
- AI output may never override the deterministic risk controls.

## Frozen and protected code
- `app/strategies/s3_gap_fill.py` is frozen (S3 / S3-LTP forward test). Any byte change fails `tests/test_frozen_s3.py`. Do not edit it, and do not add a baseline entry yourself; that needs the owner's written approval.
- Change these only when the owner asks, and log the change in STRATEGY_LAB:
  - `app/engine/runner.py`
  - `app/config/settings.py`
  - `scripts/scheduled_session.py`
  - `app/market_data/news.py`
  - `app/market_data/gift_nifty.py`
  - `app/storage/csv_store.py`
  - GPT prompts and AI budgets
- Never alter journals or recorded data under `data/` or `C:\NiftyData\`. They are append-only evidence.

## Live calls, money and background processes
- **Paid or live API calls need the owner's approval for that specific purpose.** This covers Upstox, OpenAI and Anthropic.
- `scripts/intel_validate_live.py` has a lifetime cap of 7 requests (`C:\NiftyData\intel\_budget\live_validation.json`). Run `--plan` first. Never run `--confirm` without a fresh Upstox token and an explicit instruction.
- Do not start, stop or replace long-running processes without the owner's instruction. That includes the intel collector, the watchers and the trading session. Never register Windows scheduled tasks.
- Only one intel collector can run (`INTEL.lock`). Stop it cleanly with `C:\NiftyData\intel\STOP`, never by killing it.
- Time windows (IST):
  - 09:25–09:35: no network requests from intel code.
  - 09:29:30–09:31:00: no writes at all (the S3 decision).

## Market-intelligence package (`intel/`)
- `intel/` must never import `app.config`, `app.broker`, `app.market_data`, `app.engine`, `app.strategies`, `app.storage`, the OpenAI/Anthropic SDKs or websocket libraries. `tests/test_frozen_s3.py` enforces this.
- Adding a data source requires all of the following:
  - checking the source's terms, robots.txt, and that automated access is allowed. Do not bypass bot protection;
  - a per-source budget in the config;
  - a schema check;
  - point-in-time fields (`available_at` is never invented; backfill is never `pit_eligible`);
  - fixture tests;
  - an entry in `docs/INTEL.md`.
- Sentiment labels and features are shadow research data only. Nothing in `app/` may read them.

## Working style
- Run `.\.venv\Scripts\python.exe -m pytest -q` before you finish. Report the exact pass/fail count.
- Prefer small, reviewable changes. Leave other contributors' work in place. Flag conflicts in STRATEGY_LAB instead.
- A passing fixture test does not prove a live API behaves the same way. Say which one you verified.
- Do not claim a strategy works without out-of-sample evidence. See STRATEGY_LAB ground rules.
