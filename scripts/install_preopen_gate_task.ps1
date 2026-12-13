# rc-.42: persistent pre-open gate, independent of VS Code / Claude sessions.
# Registers Windows task Nifty50-PreOpen-Gate (weekdays 08:50, then RETRIES every 15 minutes until
# 10:20 IST; rc-.44). A retry does nothing when today already has a valid PASS (it never revokes one);
# it only matters when an earlier run failed or did not run. Read-only gate: it
# never sends orders and never touches data\LIVE_STOP. Uses the signed-in user's session.
# Run once after rc-.42 is deployed:  powershell -ExecutionPolicy Bypass -File scripts\install_preopen_gate_task.ps1
$ErrorActionPreference = 'Stop'
$projectPath = Split-Path -Parent $PSScriptRoot
if ((Get-TimeZone).Id -ne 'India Standard Time') {
    throw 'This schedule expects Windows India Standard Time.'
}
$pythonw = Join-Path $projectPath '.venv\Scripts\pythonw.exe'
$gate = Join-Path $PSScriptRoot 'preopen_gate.py'
if (-not (Test-Path -LiteralPath $pythonw)) { throw "Missing $pythonw" }
if (-not (Test-Path -LiteralPath $gate)) { throw "Missing $gate (deploy rc-.42 first)" }
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
# rc-.44: --scheduled = a delayed start after 10:30 (StartWhenAvailable after a wake) writes nothing.
$action = New-ScheduledTaskAction -Execute $pythonw -Argument ('"' + $gate + '" --scheduled') -WorkingDirectory $projectPath
$days = 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday'
# rc-.44: 08:50 then a retry every 15 minutes until 10:20 (keep in step with GATE_RUN_TIMES in
# app/reports/early_alerts.py). Each run takes well under the 10-minute limit, IgnoreNew drops a start
# while one is running, and the script's own per-day lock serialises manual runs.
$times = '08:50', '09:05', '09:20', '09:35', '09:50', '10:05', '10:20'
$triggers = @($times | ForEach-Object { New-ScheduledTaskTrigger -Weekly -DaysOfWeek $days -At $_ })
$taskSettings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 10)
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName 'Nifty50-PreOpen-Gate' -Action $action -Trigger $triggers `
    -Settings $taskSettings -Principal $principal -Force `
    -Description 'rc-.44 pre-open gate (08:50, retries every 15 min to 10:20 IST weekdays): release, repricing OFF, auth, broker flat, order route, funds within LIVE_CAPITAL_ALLOCATION, reconciliation. Writes data\<day>\preopen_gate.json (signed). The engine accepts no real entry without today''s PASS. Never sends orders; never touches LIVE_STOP.' |
    Select-Object TaskName, State
Get-ScheduledTaskInfo -TaskName 'Nifty50-PreOpen-Gate' | Select-Object NextRunTime
