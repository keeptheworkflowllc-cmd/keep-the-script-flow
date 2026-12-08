# Copyright (c) 2026 Josue Ivan Sanchez. All rights reserved.
# stop-keep-the-script-flow.ps1 - stop the KTSF server by port, including
# orphans left behind when a Task Scheduler stop kills powershell.exe only.
# Modelled on stop-keep-the-tunnel-flow.ps1 (same port-based tree-kill
# idea, port 8422 instead of 8421).
$conn = Get-NetTCPConnection -State Listen -LocalPort 8422 -ErrorAction SilentlyContinue
if (-not $conn) { Write-Host "Port 8422 already quiet."; exit 0 }
$pids = $conn.OwningProcess | Select-Object -Unique
foreach ($p in $pids) {
    $proc = Get-Process -Id $p -ErrorAction SilentlyContinue
    Write-Host "Stopping $($proc.ProcessName) (PID $p) listening on 8422..."
    Stop-Process -Id $p -Force
}
Start-Sleep -Seconds 2
if (Get-NetTCPConnection -State Listen -LocalPort 8422 -ErrorAction SilentlyContinue) {
    Write-Host "STILL LISTENING on 8422 - investigate before continuing."; exit 1
}
Write-Host "Port 8422 quiet."
