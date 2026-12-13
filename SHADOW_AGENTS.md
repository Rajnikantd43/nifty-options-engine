# Master and child agents — shadow v1

This layer observes production analysis. It has no broker, notifier, position or
risk-engine handles. It cannot place orders, approve entries, modify risk limits,
change strategy settings, or retrain itself. Production decisions are unchanged.

| Role | Implementation |
|---|---|
| Master | Deterministic coordinator, bounded background queue, persistence and agreement reporting |
| Analyst | Reuses the existing production AI review; does not pay for a duplicate call |
| Predictor | Untrained statistical zero-drift random-walk volatility benchmark |
| Challenger | Separate AI review with an independent prompt, without analyst prose |
| CALL advocate | Independent bullish case or abstention, followed by one rebuttal |
| PUT advocate | Independent bearish case or abstention, followed by one rebuttal |

Predictor uses 12–36 returns from consecutive same-session closed five-minute
bars. It produces 15/30/60-minute point and range forecasts. The point forecast
is the last close; range width is normal-theory 80% using log-return volatility
and square-root-of-time scaling. This is nominal, NOT validated 80% coverage.
Directional probabilities are null until a model is trained and calibrated.
It is a benchmark to beat, not a claim of a predictive trading edge. No
overnight forecasts or targets beyond 15:30 are generated.

Every forecast records actual issue time, source/anchor time and target time.
It is saved before the challenger API call. A restart cannot reissue or replace
the same candle's forecast. Stale (>90s) snapshots, stale bars, insufficient data,
missing bars or failed source-health checks cause abstention. Headlines remain
untrusted data. Delayed GIFT and missing-news statuses remain explicit.

On subsequent cycles, the master scores forecasts against the exact target
candle close. Missing outcomes remain pending; no prices or P&L are invented.
The late-day/session-stop case can leave forecasts pending until another cycle
supplies the necessary bars. Overlapping forecasts are not independent samples.

Reports: `data/shadow_agents/YYYY-MM-DD/cycle-HHMM.json`.
The runtime heartbeat includes worker status, completed/dropped tasks and safe
error types. Queue capacity is four; overload drops research tasks rather than
blocking the trading loop. The worker is a daemon; unfinished calls during
process shutdown may leave a saved report with a PENDING challenger.

In VS Code, view live lifecycle and input mappings in the integrated terminal:

```powershell
.\.venv\Scripts\python.exe scripts\watch_shadow_agents.py --watch --refresh 5
```

The monitor reads the heartbeat and newest cycle report without network calls.
It shows each child agent as WORKING, REST, DISABLED or OFFLINE; while the
session is open it displays the next five-minute cycle. When offline it shows
the Windows task's next run time. The task starts the paper session daily at
09:05 IST when enabled, Windows is signed in and powered on, and the broker
token is valid.

Warning/block agent notifications use the configured alert channels. An email
is sent only when the set of warning/blocking agents changes, with a 15-minute
cooldown; routine INFO/OK results and each five-minute cycle are not emailed.
The notification is reserved before delivery so a restart cannot repeat the
same warning burst. Delivery outcome is shown in the heartbeat/monitor. Email
credentials remain in `.env` and are never included in agent reports.

Controls:
- `SHADOW_AGENTS_ENABLED=True` enables the layer on session start.
- `SHADOW_MAX_CALLS_PER_DAY=15` caps ADDITIONAL challenger attempts, separate
  from the existing production AI budget. Set 0 for predictor/analyst only.
- At most one challenger attempt per fixed 15-minute clock slot. Slot and daily
  attempts are persisted before calling the provider; restarts do not reset them.
- Uses the configured AI provider/model. Calls add cost; forecast and master
  calculations themselves do not call an AI provider. Provider failure/invalid
  output is explicitly recorded and cannot affect the production decision.

Read a summary without network calls:

```powershell
.\.venv\Scripts\python.exe scripts\report_shadow_agents.py --date 2026-10-09
```

This first version is not a trained up/down classifier, a learned ensemble or
an autonomous strategy optimizer. Technical/option computations remain the
existing evidence pipeline. Separate global-news specialists and an automated
research agent are later phases requiring their own evaluation.

## CALL/PUT debate (shadow only)

Enabled through `SHADOW_DEBATE_ENABLED=True`. Both advocates receive the same
timestamped snapshot plus the last 20 eligible closed OHLCV candles, not a chart
screenshot. First assessments do not include the opposing agent's answer. Each
then receives the other's first assessment for exactly one rebuttal. Each may
abstain; agreement/confidence is not evidence of predictive accuracy.

The deterministic master labels the result CALL_CASE_ONLY, PUT_CASE_ONLY,
CONFLICTING_CASES, BOTH_ABSTAIN or INCOMPLETE. These are opinion summaries, never
BUY/SELL approvals. The existing production decision is preserved. The existing
challenger receives complete debate arguments when its freshness/budget checks
allow a review; otherwise no independent final critique is claimed.

Automatic debate runs on a deterministic candidate or a regime change (including
the first observed regime after startup), at most once per 15-minute clock slot.
`SHADOW_DEBATE_MAX_CALLS_PER_DAY=8` permits at most two four-call debates daily,
ADDITIONAL to analyst/challenger budgets. Four attempts are reserved before a
debate; unused reservations are retained on failure. Provider timeout is at most
10 seconds per call; no rebuttal is begun after 45 seconds of elapsed debate.
The background queue isolates these calls from position monitoring. No adaptive
risk changes, strategy rewrites or remote messages are made.

Reports are `data/shadow_agents/YYYY-MM-DD/debate-*.json` plus readable `.md`.
Completed debates are also attached to the shadow cycle report. Automatic runs
reject stale (>90s), future, unhealthy or chart-less snapshots. A process-wide
file lock serializes manual and automatic budget reservations. Restarts preserve
the budget and interval markers.

Explicit one-off paid diagnostic:

```powershell
.\.venv\Scripts\python.exe scripts\check_shadow_debate.py
```

This uses the latest recorded snapshot and marks output SHADOW_RECORDED_TEST;
it does not claim the snapshot is current or backdate forecast creation. It
consumes the same debate budget and interval allowance and sends no emails.

First test used 2026-10-09 11:55 data: both advocates initially abstained, then
the PUT rebuttal supported its side while CALL remained NO_TRADE. This is a
model opinion only. The example contains ambiguous open-interest interpretations
and occasional conflation of GIFT with the underlying; numerical/schema checks
cannot validate semantic reasoning. Full argument quality and predictive value
remain unproven. Shadow output must not be treated as actionable advice.
