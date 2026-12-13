$ErrorActionPreference = 'Stop'
$projectPath = Split-Path -Parent $PSScriptRoot
if ((Get-TimeZone).Id -ne 'India Standard Time') {
    throw 'This schedule expects Windows India Standard Time.'
}
$pythonPath = Join-Path $projectPath '.venv\Scripts\pythonw.exe'
$scriptPath = Join-Path $PSScriptRoot 'morning_brief.py'
if (-not (Test-Path -LiteralPath $pythonPath)) { throw 'Project pythonw.exe missing.' }
$action = New-ScheduledTaskAction -Execute $pythonPath -Argument ('"' + $scriptPath + '" --send') -WorkingDirectory $projectPath
$trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At '09:00'
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -WakeToRun -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 10)
$principal = New-ScheduledTaskPrincipal -UserId ([System.Security.Principal.WindowsIdentity]::GetCurrent().Name) -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName 'Nifty50-Morning-Brief' -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Description 'Weekdays 09:00 IST: build the report-only morning brief from stored data and email it. No market requests, no orders.' -Force | Select-Object TaskName,State
