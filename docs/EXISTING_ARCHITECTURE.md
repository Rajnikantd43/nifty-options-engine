# EXISTING_ARCHITECTURE.md

## Current audit: 2026-10-08

The historical audit below is retained. The current repository contains 60 app
Python files and 16 test modules; baseline verification is 688 passing tests.
Phase 1 settings and Phase 2 OAuth remain reusable. Broker REST/V3 streaming,
candles, indicators, structure, option analytics, regime/evidence, optional AI,
risk, notifications, positions, CSV journals, scheduler, replay and reports now
exist. No duplicate strategy implementation or V2 feed endpoint was found.
No lint configuration or Git metadata was found in this workspace.

Security audit scanned 109 source/config/documentation/log/CSV files, excluding
dependencies and caches. Two configured secret values were checked without
printing them; no copies outside .env or recognizable JWT/Anthropic key patterns
were detected. This is a targeted scan, not a guarantee against all secret formats.
Local .env and runtime directories are ignored. No credential values belong here.

Confirmed integration weaknesses to address in the current hardening pass:

- Tick-driven candle closure bypasses runner CSV persistence; historical warm-up
  is not persisted for replay, and shutdown can mark partial bars closed.
- Health does not block a closed market, future timestamps, or an old last bar;
  stale VIX values can still enter analysis.
- Calendar outages default weekdays to open; feed segment status is unused.
- Dry-run can succeed with insufficient warm-up.
- Recovery detects an open position ID but does not reconstruct/adopt its state.
- Replay assigns zero age to old chains and lacks sufficient warm-up history.
- AI parsing accepts incomplete schema and downgrades invalid confidence silently.
- Single-lot partial closes miss final risk/state bookkeeping.
- Storage errors are swallowed without consistently blocking subsequent entries.

These are gaps in integration coverage despite the passing unit suite. Existing
CSV schemas and saved sessions must be preserved; new recovery metadata uses
additional CSV files. Tests must exercise the actual runner/recovery boundary.

The new pasted plan targets checkpoints A–K, not a dashboard or a statistically
validated strategy. Dashboard/futures/full walk-forward research remain separate
scope. See OPERATIONS.md for operating procedures.

Audit of the repository as found on 2026-09-28, before Phase 3+ implementation.
This document records what Phase 1 and Phase 2 actually contained, what was kept,
and what was changed. It is a historical record — see `README.md` for the
current system.

## 1. Files found

| Path | Size | Verdict |
| --- | --- | --- |
| `main.py` | 2.5 KB | Kept, extended into a multi-mode CLI |
| `app/__init__.py` | 42 B | Kept |
| `app/config/__init__.py` | 33 B | Kept |
| `app/config/settings.py` | 2.9 KB | Kept, extended with strategy/risk/alert/AI config |
| `app/broker/__init__.py` | 56 B | Kept |
| `app/broker/auth.py` | 3.5 KB | Kept unchanged (correct OAuth) |
| `app/broker/upstox.py` | 4.7 KB | Kept, extended with market-data endpoints |
| `tests/test_config.py` | 1.8 KB | Kept unchanged |
| `tests/test_broker.py` | 5.8 KB | Kept unchanged |
| `.env` | 297 B | Credential values were **empty** |
| `.env.example` | 425 B | Kept, extended |
| `.gitignore` | 133 B | Kept, extended |
| `README.md` | 9.8 KB | Rewritten (documented a stale layout) |
| `requirements.txt` | 61 B | Extended |

Baseline test result: **44 passed in 0.43s** (`python -m pytest -q`).
Interpreter: CPython 3.11.2 in `.venv`.

## 2. Existing authentication (Phase 2)

`app/broker/auth.py` implements the Upstox authorization-code flow:

- `authorization_url()` builds `/v2/login/authorization/dialog` with a
  128-bit `secrets.token_urlsafe(32)` state value, and refuses redirect URIs
  that carry a query string, fragment, or userinfo. Plain HTTP is permitted
  only for `localhost`, `127.0.0.1`, `::1`.
- `callback_code()` compares scheme/netloc/path against the registered
  redirect URI, requires exactly one `state` and one `code` parameter,
  compares state with `secrets.compare_digest`, and rejects `error=` callbacks.
- `login()` reads the callback through `getpass.getpass` so the code and state
  never appear in terminal scrollback or shell history, then writes **only**
  `UPSTOX_ACCESS_TOKEN` back to `.env` via `dotenv.set_key`, preserving all
  other entries. The token is never printed.

`app/broker/upstox.py` wraps two endpoints behind `UpstoxClient`:

- `POST /v2/login/authorization/token` (`exchange_code`)
- `GET /v2/user/profile` (`check_connection`)

`_request()` applies `timeout=(5, 20)`, `allow_redirects=False` (so credentials
are never replayed to a redirect target), maps 400/401/403/429 to fixed safe
strings, and raises `BrokerError` — which by contract carries no response body
or credential material. Single-use authorization codes are never retried.

**Assessment: correct and well-tested. Kept verbatim.**

## 3. Working functionality

- Configuration loading with documented precedence (process env overrides
  `.env`), no mutation of the passed mapping, and an absent `.env` tolerated.
- `dotenv_values(..., interpolate=False)` so `$` in a secret stays literal.
- All four credential fields declared `field(repr=False)`, so `repr(settings)`
  and any accidental f-string of the settings object cannot leak them.
- Fail-closed live-trading gate in `Settings.__post_init__`.
- Offline `python main.py startup` performing zero network calls.
- OAuth login and read-only connection check, as above.

## 4. Broken or missing functionality

Everything past authentication. Absent at audit time: market data feed,
candle construction, historical warm-up, indicators, market structure,
support/resistance, option contract discovery, option chain, option metrics,
volatility/VIX handling, regime classification, evidence scoring, signal
engine, AI layer, risk engine, contract selection, notifications, paper
positions, exit engine, CSV persistence, restart recovery, health monitoring,
scheduling, daily reports, and replay.

## 5. Duplicate functionality

None. The repository was small and non-redundant. No competing config loaders,
no second HTTP client, no copy-pasted indicator code.

## 6. Technical debt found

1. `README.md` described a module layout (`option_chain/`, `strategy/`,
   `analytics/`, `dashboard/`) that does not match the target architecture.
   Resolved by rewriting `README.md`.
2. `tests/` had no `__init__.py` and no `conftest.py`; imports resolved only
   because pytest was invoked from the repository root. Resolved by adding
   `tests/conftest.py` which puts the project root on `sys.path`.
3. `requirements.txt` omitted a WebSocket client. Resolved.
4. No `data/` or `logs/` directories, and no code creating them.
5. Access tokens expire daily at the 03:30 IST boundary with no detection
   path. Resolved by treating HTTP 401 as an explicit, actionable
   `BrokerError` surfaced in the startup banner and health monitor.
6. `PROJECT_ROOT = Path(__file__).resolve().parents[2]` is correct but
   undocumented and fragile if `settings.py` ever moves. Left as-is with a
   regression test.

## 7. Missing tests

At audit time there were tests for configuration and broker auth only.
No tests existed for anything else, because nothing else existed.

## 8. Security problems found

A full scan of `*.py`, `*.json`, `*.yaml`, `*.yml`, `*.txt`, `*.md`, `.env*`,
`logs/` and `*.csv` found:

1. **No hard-coded API keys, secrets, tokens, authorization codes or
   passwords anywhere in the repository.** The only credential-shaped strings
   were the deliberate fakes in `tests/test_broker.py`
   (`"private-token"`, `"private-secret"`), which exist specifically to assert
   they never reach logs or error messages.
2. `.env` existed with all four credential values **empty**.
3. `.gitignore` already covered `.env`, `.env.*` (with `!.env.example`),
   `logs/` and `data/`. Correct.
4. The working tree was **not** a git repository, so nothing had been
   committed — but equally, no protection was yet in effect.
5. No secret-redaction filter existed on the logging configuration. Low risk
   at Phase 2 (nothing logged payloads), but a real risk once the WebSocket
   URL — which embeds a single-use auth `code` query parameter — and AI
   request bodies are logged. Resolved by `app/utils/logging.py`, which
   installs a redaction filter on every handler.
6. Out-of-band: the Upstox API key and secret were pasted into a chat session
   during this engagement. They must be rotated in the Upstox developer
   console. No code change can undo that exposure.

## 9. Deprecated API usage

None found. Phase 2 used current `/v2` authentication endpoints. Notably the
repository did **not** contain any Market Data Feed V2 code, so there was no
discontinued-feed migration to perform.

## 10. Module naming: target vs. actual

The target structure named `broker/upstox_auth.py` and
`broker/upstox_client.py`. The repository already had working, well-tested
`broker/auth.py` and `broker/upstox.py` filling exactly those roles. They were
**not renamed**, because renaming would have churned two passing test modules
for no functional gain.

| Target name | Actual file |
| --- | --- |
| `broker/upstox_auth.py` | `app/broker/auth.py` |
| `broker/upstox_client.py` | `app/broker/upstox.py` |
| `broker/websocket_feed.py` | `app/broker/websocket_feed.py` (new) |

All other modules follow the target structure.
