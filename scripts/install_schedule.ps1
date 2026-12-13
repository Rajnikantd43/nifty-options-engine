$ErrorActionPreference = 'Stop'
$projectPath = Split-Path -Parent $PSScriptRoot
if ((Get-TimeZone).Id -ne 'India Standard Time') {
    throw 'This schedule expects Windows India Standard Time.'
}
$pythonPath = Join-Path $projectPath '.venv\Scripts\pythonw.exe'
$launcherPath = Join-Path $PSScriptRoot 'scheduled_session.py'
if (-not (Test-Path -LiteralPath $pythonPath)) { throw 'Project pythonw.exe missing.' }
$action = New-ScheduledTaskAction -Execute $pythonPath -Argument ('"' + $launcherPath + '"') -WorkingDirectory $projectPath
$trigger = New-ScheduledTaskTrigger -Daily -At '09:05'
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -WakeToRun -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew -RestartCount 40 -RestartInterval (New-TimeSpan -Minutes 10) -ExecutionTimeLimit (New-TimeSpan -Hours 8)
$principal = New-ScheduledTaskPrincipal -UserId ([System.Security.Principal.WindowsIdentity]::GetCurrent().Name) -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName 'Nifty50-Paper-Analysis' -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Description 'Daily 09:05 IST paper analysis; broker calendar gates sessions; requires signed-in Windows user and valid Upstox token. No real orders.' -Force | Select-Object TaskName,State
