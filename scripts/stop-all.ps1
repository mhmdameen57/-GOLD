# Stop every service started by start-all.ps1 (or by hand with the same commands). The
# MetaTrader 5 terminal is left open; positions at the broker keep their stops.

# A tree may already be gone (killed with its parent): taskkill's complaint is not an error.
function Stop-Tree([int]$id) { cmd /c "taskkill /PID $id /T /F >nul 2>&1" }

$patterns = [ordered]@{
  'execution'     = 'app.execution.worker'  # first: no new orders while the rest stops
  'signals'       = 'app.signals.worker'
  'live'          = 'app.data.live mt5'
  'celery-beat'   = 'celery_app beat'
  'celery-worker' = 'celery_app worker'
  'telegram'      = 'app.notifications.bot'
  'api'           = 'app.main:app'
  'frontend'      = 'scripts/dev-server.js'
  'redis'         = 'GarnetServer'
}

Write-Host "Gold platform - stopping" -ForegroundColor Cyan
foreach ($name in $patterns.Keys) {
  $found = @(Get-CimInstance Win32_Process | Where-Object {
      $_.CommandLine -and $_.CommandLine -like "*$($patterns[$name])*" -and $_.ProcessId -ne $PID
    })
  if (-not $found) {
    Write-Host ("  {0,-15} not running" -f $name) -ForegroundColor DarkGray
    continue
  }
  foreach ($p in $found) { Stop-Tree $p.ProcessId }
  Write-Host ("  {0,-15} stopped" -f $name) -ForegroundColor Green
}
# dev-redis.ps1 hosts Garnet: its window has nothing left to do.
Get-CimInstance Win32_Process |
  Where-Object { $_.CommandLine -like '*dev-redis.ps1*' -and $_.ProcessId -ne $PID } |
  ForEach-Object { Stop-Tree $_.ProcessId }
