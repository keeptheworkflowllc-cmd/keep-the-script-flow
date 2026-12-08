# Copyright (c) 2026 Josue Ivan Sanchez. All rights reserved.
# KeepTheScriptFlow - double-click to run. Opens on http://127.0.0.1:8422
# -NoPrompt: watchdog / scheduled-task launches pass this so the error
# paths exit promptly instead of hanging on Read-Host with no console
# and no user. Double-click (no flags) keeps every prompt.
# Modelled on start-keep-the-tunnel-flow.ps1 (same token-file split and
# pre-flight check, adapted for this program).
param([switch]$NoPrompt)
Set-Location $PSScriptRoot
$python = Get-Command python -ErrorAction SilentlyContinue
if (-not $python) {
    Write-Host "Python was not found on PATH. Install Python 3.12 or add it to PATH, then try again."
    if (-not $NoPrompt) { $null = Read-Host "Press Enter to close" }
    exit 1
}
# Token file split (see README.md): the token lives in its own
# ACL-restricted file outside this folder, never in this script. If
# the file exists, load it - it sets $env:KEEPTHESCRIPTFLOW_TOKEN and
# nothing else. The Test-Path guard means a missing file does not break
# a setup where the env var is provided another way (e.g. the scheduled
# task's environment).
$tokenFile = Join-Path $env:USERPROFILE "KeepTheScriptFlow-Token.ps1"
if (Test-Path $tokenFile) { . $tokenFile }
# Pre-flight check: fail loudly here, naming the variable (never its
# value), instead of silently failing inside Task Scheduler. The server
# itself also refuses to start (exit 78) without the token - there is
# no unauthenticated fallback.
if (-not $env:KEEPTHESCRIPTFLOW_TOKEN) {
    Write-Host "ERROR: KEEPTHESCRIPTFLOW_TOKEN is not set - refusing to start unauthenticated."
    Write-Host "Create the token file (see README.md) or set the env var, then try again."
    if (-not $NoPrompt) { $null = Read-Host "Press Enter to close" }
    exit 78
}
python server.py
if (-not $NoPrompt) { $null = Read-Host "Server stopped. Press Enter to close" }
