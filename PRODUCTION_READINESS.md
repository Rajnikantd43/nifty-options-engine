# Live paper-analysis readiness — October 8, 2026

This deployment uses real Upstox data and real email delivery. It contains no
real-order execution path. It is running under supervised acceptance, not yet
certified for unattended production operation.

## Verified

- Broker authentication, instrument discovery, option chains, calendar and V3 feed.
- Historical warm-up, indicators, deterministic signals, risk gates and paper lifecycle.
- Gmail accepted setup, entry, exit and daily-summary messages during live runs.
- OpenAI accepted the configured key/model and returned valid structured JSON.
- At 14:20 IST the live engine recorded an OpenAI NO_TRADE/HIGH review of the
  current closed candle in 5.015 seconds. It agreed with the deterministic
  NO_TRADE. Numeric-claim validation removed one unsupported reason before use.
- 728 offline tests passed after operational safeguards and replay fixes;
  dependencies are consistent.
- A second live AI review at 14:25 IST returned valid NO_TRADE/HIGH. The live
  14:20 AI review was sent as a verification report and accepted by Gmail SMTP.
- Session locking, CSV recovery and clean restart worked during live sessions.
- Required AI blocks entries if the provider/call budget is unavailable; required
  remote notifications cannot be masked by a successful console print.
- Attempted live AI requests are reserved in the daily `ai_usage.json` before
  sending. A restart restores the counter. Setup verification calls are separate.
- `data/runtime_status.json` is atomically refreshed approximately every five
  seconds while the scheduler is idle. Long synchronous API/email operations
  can delay it. Inspect its timestamp as well as its `running` value.
- Windows idle sleep is inhibited while the scheduler runs and restored on exit.
  Explicit sleep, lid policy, reboot, power loss and network loss remain possible.

## Outstanding acceptance gates

- Complete an uninterrupted full market-day soak with required AI and email.
- Prove operational recovery after a real network interruption without missing
  market evidence. Mocked failure tests alone do not meet this gate.
- The October 8 position `20261008-1320-PUT-22250` closed during a network gap
  without an exit quote. The last saved quote precedes closure by over twelve
  minutes. No exact exit value can be derived from it. Its result stays excluded
  from P&L and today's new entries stay blocked. Do not edit it to invent a fill,
  clear the risk flag, or change the date merely to resume entries. A new trading
  day's risk state is separate; the unresolved historical record remains visible.

## Operator procedure

1. Keep the host online and powered. Renew Upstox authentication when rejected.
2. Verify local API billing and SMTP credentials. Never share `.env` or secrets.
3. Run `main.py --mode dry-run`, then `main.py --mode paper-live` using `.venv`.
4. Inspect the heartbeat, CSV decision records and logs. Treat an old heartbeat
   as an incident even when its last recorded feed state says CONNECTED.
5. Stop with `data/STOP` or Ctrl+C and wait for shutdown before restarting.
6. Do not start duplicate sessions. A stopped process cannot monitor itself;
   unattended service supervision/host alerting must be validated separately.

Configured live policy: AI required, remote email required, AI reviews of NO_TRADE
cycles enabled, and at most 90 live AI attempts per trading day. When the budget
is exhausted, analysis continues but new entries require restored AI availability.

## Scope limits

CSV writes across files are not transactional. Tick gaps and mid-candle startup
can affect locally built bars. Recorded shutdown exits are replayed as external
events using their saved quotes (including missing quotes), with second-resolution
ordering handled explicitly. All 15 live candle decisions through 14:25 matched
replay in a timestamp-by-timestamp comparison. Daily summary categories differ
from raw cycle decision counts because exit events are aggregated separately.
Fees, taxes, slippage and strategy calibration are not complete. Synchronous
AI/SMTP/REST work can delay paper stop checks. These limits prevent a claim of
full unattended production readiness and are not a claim of profitable results.
