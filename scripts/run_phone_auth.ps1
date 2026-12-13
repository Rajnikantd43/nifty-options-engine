$ErrorActionPreference = 'Stop'
$projectPath = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $projectPath
$logDir = Join-Path $projectPath 'logs'
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$logPath = Join-Path $logDir ('phone-auth-' + (Get-Date -Format 'yyyyMMdd') + '.log')
$python = Join-Path $projectPath '.venv/Scripts/python.exe'
# Native stderr must not become a terminating error under 'Stop' (Windows PowerShell 5.1).
$ErrorActionPreference = 'Continue'
# 8 Nov: follow the engine's exchange calendar, not weekdays. Weekend special sessions
# (Muhurat) get a request; exchange holidays do not (no session; the relay VM stays off).
# Exit 4 = closed; any other failure falls through to the normal renewal path.
& $python -u -m scripts.upstox_phone_auth session *>> $logPath
if ($LASTEXITCODE -eq 4) { exit 0 }
# Both renewal paths stay available: a token from `python main.py login --listen` (or an
# earlier approval) that still works means no phone request and no VM start.
& $python -u -m scripts.upstox_phone_auth check *>> $logPath
if ($LASTEXITCODE -eq 0) { exit 0 }
# The notifier relay is the Azure VM; start it first (no-op if running).
$az = 'C:\NiftyData\tools\azcli\bin\az.cmd'
if (Test-Path -LiteralPath $az) {
    & $az vm start -g nifty-orders -n nifty-orders --output none *>> $logPath
    Start-Sleep -Seconds 20   # sshd and Caddy come up after the VM reports running
}
# Script outputs only fixed status messages; no request bodies or credentials.
& $python -u -m scripts.upstox_phone_auth run --scheduled *>> $logPath
exit $LASTEXITCODE
