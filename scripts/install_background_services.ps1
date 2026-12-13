# Register Nifty50-Background-Services: run scripts/start_background.ps1 one minute after
# logon (network up) and at 06:50 on weekdays (repairs anything that died overnight).
# Owner-approved 2026-10-17. Current user, interactive, limited rights; no credentials.
$ErrorActionPreference = 'Stop'
$projectPath = Split-Path -Parent $PSScriptRoot
if ((Get-TimeZone).Id -ne 'India Standard Time') {
    throw 'This schedule expects Windows India Standard Time.'
}
$launcher = Join-Path $PSScriptRoot 'start_background.ps1'
if (-not (Test-Path -LiteralPath $launcher)) { throw 'start_background.ps1 missing.' }
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$action = New-ScheduledTaskAction -Execute 'powershell.exe' `
    -Argument ('-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "' + $launcher + '"') `
    -WorkingDirectory $projectPath
$logon = New-ScheduledTaskTrigger -AtLogOn -User $user
$logon.Delay = 'PT1M'
$morning = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At '06:50'
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -WakeToRun -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 5)
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName 'Nifty50-Background-Services' -Action $action -Trigger @($logon, $morning) `
    -Settings $settings -Principal $principal -Force `
    -Description 'At logon and weekdays 06:50: start the alert watcher, intel collector and dashboard if not running (respects STOP files). No trading session, no orders.' |
    Select-Object TaskName, State
