# Upstox news context

Enabled locally on 2026-10-08. This is an optional input to paper analysis,
not an entry trigger or a replacement for price, option-chain or risk checks.

## Coverage and operation

- Uses the documented read-only `GET /v2/news` endpoint with explicit instrument
  keys. No account holdings/positions queries and no article-page scraping.
- Initial universe: Reliance (`NSE_EQ|INE002A01018`) and HDFC Bank
  (`NSE_EQ|INE040A01034`). This is limited company coverage, NOT all Nifty 50
  constituents, broad market news, GIFT Nifty, or global/overnight price cues.
- **Data correction 2026-10-10 (operational, not a strategy change):** from
  2026-10-08 to 2026-10-10 the second key was `NSE_EQ|INE040H01021`, which the
  Upstox NSE master identifies as SUZLON ENERGY LIMITED, not HDFC Bank. News
  contexts recorded in that period (decision_inputs.csv `news_context`, runtime
  status, shadow-agent cycles, AI reviews) may contain Suzlon articles labelled
  as HDFC Bank coverage and are potentially contaminated. They are preserved
  unchanged; see `docs/STRATEGY_LAB.md` and `docs/NEWS_KEY_CORRECTION.md`.
- A separate daemon worker and HTTP session refresh every 300 seconds during
  the paper session. Position monitoring never waits for a news response.
  One request per refresh, connect/read timeouts 3/5 seconds, no redirect or
  immediate retries. The next refresh retries failures.
- First page only, up to 100 results. Additional pages, when reported by the
  API, and omitted eligible articles are explicitly identified in the context.
- Accept only articles published within 24 hours, with valid timestamps and
  HTTPS source links. Reject future publication times. Deduplicate by source
  URL or headline/publication time, merging company associations.
- Keep at most eight recent articles in the AI payload; headlines and API
  summaries are bounded to 300 and 600 characters. No full articles fetched.
- Publication time and local observation time are both retained. An observation
  cannot be used before it was fetched. Cache older than 900 seconds is stale.
  Refresh failure immediately removes articles from usable AI context.
- `AVAILABLE`, `NO_RECENT_NEWS`, `PENDING`, `UNAVAILABLE`, `STALE`,
  `NOT_YET_OBSERVED`, and `DISABLED` are explicit states. Missing news is unknown,
  not neutral sentiment. This optional layer does not itself block all entries.

## AI, alerts and audit

The existing AI call evaluates the implications of recent news in its supporting
reasons, conflicts and risk flags. No extra AI call, numeric sentiment score or
model retraining is added. News text is untrusted data; embedded instructions
must be ignored. Deterministic candidate and risk gates retain authority.

Each cycle persists its exact `news_context` in `decision_inputs.csv`, and replay
reuses it without contacting Upstox. Existing journals without news still load.
The runtime heartbeat contains the latest context. Entry emails include news
status and up to three timestamped source links; there is no new news-only email.
AI review follows existing candidate/review scheduling, not every incoming article.

## Controls and verification

Local `.env`: `NEWS_ENABLED=True`. Defaults and tuning controls are documented
in `.env.example`. Set it to False and restart the session to disable the feed.
The scheduled session reads the updated code/configuration on its next start.
Its existing daily Upstox token requirement still applies.

Run a read-only diagnostic from the project directory:

```powershell
.\.venv\Scripts\python.exe scripts\check_news.py
```

Writes `data/api_checks/upstox_news_integration.json` without credentials.
It sends no AI requests, alerts or orders. Exit 0 means a valid response, even
when no recent news exists; exit 1 indicates disabled/unavailable/unusable data.

Live check at 2026-10-08 22:46 IST: successful response, four old articles
excluded, zero eligible recent articles, no additional pages reported.
Offline tests cover input validation, freshness, observation-time lookahead,
deduplication, outages, recovery, bounded output, nonblocking worker behavior,
configuration, replay compatibility and AI/alert integration.

This initial integration does not establish any predictive trading benefit.
It is not a full market-hours soak test. Paper trading only; no order methods.

API reference: https://upstox.com/developer/api-documentation/get-news/
