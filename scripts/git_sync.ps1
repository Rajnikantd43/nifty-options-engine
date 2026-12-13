# One-shot: run the frozen-S3 guard and commit all tracked-eligible changes LOCALLY.
# Usage: .\scripts\git_sync.ps1 [-Message "text"] [-Push]
# Pushing needs the explicit -Push switch (owner decision 2026-10-21); -NoPush is accepted and ignored.
param([string]$Message = "", [switch]$Push, [switch]$NoPush)
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath (Split-Path -Parent $PSScriptRoot)

$env:Path = [Environment]::GetEnvironmentVariable('Path','Machine') + ';' + [Environment]::GetEnvironmentVariable('Path','User')
if (-not (Get-Command git -ErrorAction SilentlyContinue)) { throw 'git not found on PATH' }
if (-not (git config user.email)) { throw 'Set identity first: git config user.email "<you>@users.noreply.github.com"' }

& .\.venv\Scripts\python.exe -m pytest tests/test_frozen_s3.py -q
if ($LASTEXITCODE -ne 0) { throw 'Frozen-S3 / import-boundary test failed; not committing.' }

git add -A
$blocked = git diff --cached --name-only | Select-String -Pattern '(^|/)\.env$|(^|/)[^/]*(token|credential|secret)[^/]*\.(json|txt|ya?ml)$|\.(pem|key)$|^(data|logs)/' -CaseSensitive:$false
if ($blocked) { throw "Refusing to commit sensitive-looking paths; index left intact:`n$($blocked -join "`n")" }

if (-not (git diff --cached --name-only)) { Write-Output 'Nothing to commit.'; return }
if (-not $Message) { $Message = "Sync $(Get-Date -Format 'yyyy-MM-dd HH:mm') IST" }
git commit -q -m $Message
git log -1 --oneline

if (-not $Push) { Write-Output 'Committed locally; not pushed (use -Push to push).'; return }
if (-not (git remote)) { Write-Output 'No remote configured; committed locally only.'; return }
git push -u origin main
