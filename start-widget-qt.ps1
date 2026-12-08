# Copyright (c) 2026 Josue Ivan Sanchez. All rights reserved.
# KeepTheScriptFlow floating widget (Qt rebuild) - double-click to run.
# No console window. Starts widget_qt.py with pythonw, detached, so
# the launcher exits and nothing stays on screen except the widget
# itself.
#
# The widget talks to the server on http://127.0.0.1:8422. If the server
# is not up yet, the widget retries for ~30 s and then shows
# "server not running - start KeepTheScriptFlow" instead of crashing, so
# starting the widget first is harmless - but start the server first
# (start-keep-the-script-flow.ps1, or the scheduled task) for the list
# to be live immediately. The widget asks for the run token itself with
# a masked entry; this launcher never touches a token.
#
# First-run debugging: run `pythonw widget_qt.py` from a terminal in this
# folder instead, so a startup error is visible. A syntax error in the
# widget shows nothing when launched this way.
Set-Location $PSScriptRoot
$pythonw = Get-Command pythonw -ErrorAction SilentlyContinue
if (-not $pythonw) {
    Write-Host "pythonw was not found on PATH. Install Python 3.11 or add it to PATH, then try again."
    $null = Read-Host "Press Enter to close"
    exit 1
}
$widget = Join-Path $PSScriptRoot "widget_qt.py"
if (-not (Test-Path $widget)) {
    Write-Host "widget_qt.py not found next to this launcher."
    $null = Read-Host "Press Enter to close"
    exit 1
}
Start-Process -FilePath "pythonw" -ArgumentList "`"$widget`"" -WorkingDirectory $PSScriptRoot
