# 9 Nov: engine watchdog, every minute 09:06-15:30 on weekdays (the script itself
# checks the exchange calendar). Uses the signed-in user's session; no password stored.
$ErrorActionPreference = 'Stop'
$projectPath = Split-Path -Parent $PSScriptRoot
if ((Get-TimeZone).Id -ne 'India Standard Time') {
    throw 'This schedule expects Windows India Standard Time.'
}
$pythonw = Join-Path $projectPath '.venv/Scripts/pythonw.exe'
$script = Join-Path $PSScriptRoot 'engine_watchdog.py'
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$action = New-ScheduledTaskAction -Execute $pythonw -Argument ('"' + $script + '"') -WorkingDirectory $projectPath
$trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday, Tuesday, Wednesday, Thursday, Friday -At '09:06'
$trigger.Repetition = (New-ScheduledTaskTrigger -Once -At '09:06' -RepetitionInterval (New-TimeSpan -Minutes 1) `
    -RepetitionDuration (New-TimeSpan -Hours 6 -Minutes 24)).Repetition
$taskSettings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 5)
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName 'Nifty50-Engine-Watchdog' -Action $action -Trigger $trigger `
    -Settings $taskSettings -Principal $principal -Force `
    -Description 'Weekdays 09:06-15:30 IST every minute: relaunch the daily engine task after a crash or failed start (capped, spaced); never a second engine. Same .env as the engine.' |
    Select-Object TaskName, State
