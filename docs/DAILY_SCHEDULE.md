# Daily paper analysis

Capital update (October 8): total paper capital is now ₹10,000, with the
existing 1% planned per-trade risk (₹100) and 3% daily loss threshold (₹300).
These are not guaranteed maximum losses. The 14:40 saved option snapshot
permitted zero lots under that risk budget even though one lot's premium cost
fit the cash balance. Preserve no-trade outcomes; do not widen limits to force
a profit target. Earlier records retain their original simulated capital.

Windows task: `Nifty50-Paper-Analysis`.

- Daily trigger: **09:05 IST**. Windows timezone was verified as India Standard Time.
- Starts warm-up before normal market open, then follows the broker session calendar.
- Verified holidays/closed days are skipped; calendar failure blocks startup.
- Startup failure retries every ten minutes, at most forty times. The launcher
  declines startup outside 09:00–16:00 IST and after the broker's session close.
- Wake request enabled; screen can remain locked. This uses the current user's
  interactive logon: **Windows must be signed in and the computer powered on**.
- Duplicate instances are ignored by Task Scheduler and application file locks.
- Launcher failures send at most one accepted failure email per date.
- Special evening sessions need a manual launch/configuration review.

The task was registered and launched successfully on October 8. The duplicate
session check returned success without opening a second feed. The real task
then connected to Upstox with required AI/email enabled.

## Daily authentication

The normal Upstox access token expires at 03:30 the next morning. Renew it before
09:05 using the local browser login; otherwise startup emails you and retries:

```powershell
.\.venv\Scripts\python.exe main.py login --listen --open-browser --timeout 600
```

The scheduled task does not store your broker password or automate OTP entry.
It reads `.env` at each launch. Standard token expiry is documented at
https://upstox.com/developer/api-documentation/get-token/.

## Historical AI context

Each AI review now receives up to ten prior sessions from the broker historical
warm-up data: observed open/high/low/close, return, bar coverage, and close trend.
Today's/future dates and forming bars are excluded. Current technical indicators
also use the historical warm-up. Context is recomputed for every live cycle and
reconstructed from recorded inputs during replay.

This is historical-context analysis, not online training. Model weights and risk
rules are not automatically rewritten; previous results do not establish an edge.
History may be incomplete, and its observed coverage is included in the payload.
No background AI requests run overnight; the history is supplied every market
cycle, including NO_TRADE, within the configured daily request budget.

## Operations

Logs: `logs/scheduled-YYYY-MM-DD.log`; live heartbeat: `data/runtime_status.json`.
Inspect both timestamp and health. To stop today's process gracefully, create
`data/STOP`. To suspend future daily starts, disable the task in Task Scheduler:

```powershell
Disable-ScheduledTask -TaskName 'Nifty50-Paper-Analysis'
New-Item -ItemType File -Path .\data\STOP -Force
```

To restore daily starts:

```powershell
Enable-ScheduledTask -TaskName 'Nifty50-Paper-Analysis'
```

Reinstall/update the task with `scripts/install_schedule.ps1` if the workspace
moves. It uses absolute paths; do not move the project while a session runs.
This schedule does not resolve the historical unpriced-exit incident described
in `PRODUCTION_READINESS.md` and never enables real-order placement.
