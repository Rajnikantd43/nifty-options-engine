# Start the long-running background services if they are not already running.
# Idempotent: safe at every logon and every morning. Never starts a service the owner
# stopped on purpose (STOP files). Starts no trading session and sends no orders;
# the paper engine has its own 09:05 task.
#
#   watcher    scripts/early_alerts.py     skipped while data\EARLY_ALERTS_STOP exists
#   collector  scripts/intel_session.py    skipped while <intel data_dir>\STOP exists
#   dashboard  scripts/agent_dashboard.py
#   thesis     scripts/thesis_desk.py      shadow decision record; skipped while data\THESIS_DESK_STOP exists
$ErrorActionPreference = 'Stop'
# 11 Nov 2026: services inherit UTF-8 console output; on cp1252 a rupee sign in an alert
# subject raised UnicodeEncodeError and killed the watcher.
$env:PYTHONIOENCODING = 'utf-8'
$root = Split-Path -Parent $PSScriptRoot
$pyw = Join-Path $root '.venv\Scripts\pythonw.exe'
$logs = Join-Path $root 'logs'
New-Item -ItemType Directory -Force $logs | Out-Null
$log = Join-Path $logs 'background-start.log'

function Note($text) {
    $line = '{0} {1}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $text
    Add-Content -LiteralPath $log -Value $line -Encoding utf8
}

function Running($pattern) {
    $found = Get-CimInstance Win32_Process -Filter "Name like 'python%'" |
        Where-Object { $_.CommandLine -and $_.CommandLine -match $pattern }
    return [bool]$found
}

function Launch($name, [string[]]$arguments) {
    $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
    $p = Start-Process -FilePath $pyw -ArgumentList $arguments -WorkingDirectory $root -WindowStyle Hidden -PassThru `
        -RedirectStandardOutput (Join-Path $logs "$name-$stamp.stdout.log") `
        -RedirectStandardError (Join-Path $logs "$name-$stamp.stderr.log")
    Note "$name started (pid $($p.Id))"
}

try {
    if (-not (Test-Path -LiteralPath $pyw)) { throw 'Project pythonw.exe missing.' }
    $intelData = (Get-Content -LiteralPath (Join-Path $root 'intel\intel_config_news.json') -Raw | ConvertFrom-Json).data_dir

    if (Running 'early_alerts\.py') { Note 'watcher already running' }
    elseif (Test-Path -LiteralPath (Join-Path $root 'data\EARLY_ALERTS_STOP')) { Note 'watcher NOT started: data\EARLY_ALERTS_STOP present (stopped on purpose)' }
    else { Launch 'watcher' @('-u', 'scripts/early_alerts.py') }

    if (Running 'intel_session\.py') { Note 'collector already running' }
    elseif (Test-Path -LiteralPath (Join-Path $intelData 'STOP')) { Note 'collector NOT started: intel STOP present (stopped on purpose)' }
    else { Launch 'collector' @('scripts/intel_session.py', '--config', 'intel/intel_config_news.json') }

    if (Running 'agent_dashboard\.py') { Note 'dashboard already running' }
    else { Launch 'dashboard' @('scripts/agent_dashboard.py') }

    if (Running 'thesis_desk\.py') { Note 'thesis desk already running' }
    elseif (Test-Path -LiteralPath (Join-Path $root 'data\THESIS_DESK_STOP')) { Note 'thesis desk NOT started: data\THESIS_DESK_STOP present (stopped on purpose)' }
    else { Launch 'thesis' @('-u', 'scripts/thesis_desk.py') }
}
catch {
    Note "FAILED: $($_.Exception.Message)"
    exit 1
}
