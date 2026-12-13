# Run only after a complete real phone-approved callback has been verified.
# Uses the signed-in user's session; no Windows password is stored.
$ErrorActionPreference = 'Stop'
$projectPath = Split-Path -Parent $PSScriptRoot
if ((Get-TimeZone).Id -ne 'India Standard Time') {
    throw 'This schedule expects Windows India Standard Time.'
}
$statePath = Join-Path $projectPath 'data/phone_auth/status.json'
if (-not (Test-Path -LiteralPath $statePath)) { throw 'Complete the phone-approval test first.' }
$state = Get-Content -LiteralPath $statePath -Raw | ConvertFrom-Json
if ($state.phase -ne 'VERIFIED') { throw 'A successful live callback is required before scheduling.' }
$python = Join-Path $projectPath '.venv/Scripts/python.exe'
$launcher = Join-Path $PSScriptRoot 'run_phone_auth.ps1'
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
# 9 Nov: a headless console host. With Windows Terminal as the default terminal, a plain
# powershell.exe task opened a Terminal window that stayed open and grew past 850 MB.
$action = New-ScheduledTaskAction -Execute 'conhost.exe' `
    -Argument ('--headless powershell.exe -NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "' + $launcher + '"') `
    -WorkingDirectory $projectPath
$trigger = New-ScheduledTaskTrigger -Daily -At '07:45'
$taskSettings = New-ScheduledTaskSettingsSet -StartWhenAvailable -WakeToRun `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Hours 13) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 5)
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName 'Nifty50-Upstox-Phone-Approval' -Action $action -Trigger $trigger `
    -Settings $taskSettings -Principal $principal -Force `
    -Description 'Daily 07:45 IST (Azure relay VM starts first): request Upstox phone approval, verify callback and save token. Requires signed-in Windows session and network. No orders.' |
    Select-Object TaskName, State
