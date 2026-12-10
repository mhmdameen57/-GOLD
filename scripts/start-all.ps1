# One-click local start on Windows (no Docker): Redis (Garnet), API, live MT5 prices, signal
# engine, Celery worker + beat, the execution worker (real orders) and the frontend, each in a
# hidden window with its log in backend/.data/logs, and started again if it exits (supervise.ps1).
# A service already running is left alone, so running this twice is safe. Stop everything with
# stop.bat.
#
#   start.bat                       (or: powershell -File scripts/start-all.ps1)
#   start.bat -NoExecution          everything except the execution worker: no orders are sent
param([switch]$NoExecution)
$ErrorActionPreference = 'Stop'

$root = Split-Path $PSScriptRoot -Parent
$backend = Join-Path $root 'backend'
$logs = Join-Path $backend '.data\logs'
New-Item -ItemType Directory -Force $logs | Out-Null
$env:PYTHONUNBUFFERED = '1'  # redirected stdout is block-buffered: errors would not reach the logs

function Get-EnvValue([string]$name) {
  $line = Get-Content (Join-Path $backend '.env') -Encoding utf8 |
    Where-Object { $_ -match "^\s*$name\s*=" } | Select-Object -Last 1
  if ($line) { ($line -split '=', 2)[1].Trim() } else { '' }
}

function Test-Running([string]$pattern) {
  [bool](Get-CimInstance Win32_Process |
    Where-Object { $_.CommandLine -and $_.CommandLine -like "*$pattern*" -and $_.ProcessId -ne $PID })
}

function Test-Port([int]$port) {
  [bool](Get-NetTCPConnection -State Listen -LocalPort $port -ErrorAction SilentlyContinue)
}

# Each service runs under scripts/supervise.ps1, which starts it again when it exits (R4): a
# crash no longer stops prices or order management until someone notices.
$supervisor = Join-Path $PSScriptRoot 'supervise.ps1'
function Start-Component([string]$name, [string]$pattern, [string]$file, [string]$arguments, [string]$dir) {
  if (Test-Running $pattern) {
    Write-Host ("  {0,-15} already running" -f $name) -ForegroundColor DarkGray
    return
  }
  $supervised = "-NoProfile -ExecutionPolicy Bypass -File `"$supervisor`" -Name $name -Exe $file " +
    "-Arguments `"$arguments`" -Dir `"$dir`" -Logs `"$logs`""
  $p = Start-Process -FilePath 'powershell.exe' -ArgumentList $supervised -WindowStyle Hidden -PassThru
  Write-Host ("  {0,-15} started (supervisor pid {1})" -f $name, $p.Id) -ForegroundColor Green
}

function Wait-Until([scriptblock]$check, [int]$seconds, [string]$what) {
  $deadline = (Get-Date).AddSeconds($seconds)
  while (-not (& $check)) {
    if ((Get-Date) -gt $deadline) { throw "$what did not start in $seconds s - see $logs" }
    Start-Sleep -Milliseconds 500
  }
}

Write-Host "Gold platform - starting" -ForegroundColor Cyan

# This machine can place orders: the services refuse the public development SECRET_KEY
# (app.config), and would only fail inside their hidden windows. Say it here instead.
$secret = Get-EnvValue 'SECRET_KEY'
if ((Get-EnvValue 'MT5_TRADING_PASSWORD') -and ($secret.Length -lt 32 -or $secret.StartsWith('dev-only'))) {
  Write-Host "SECRET_KEY in backend/.env is missing or weak, and this machine can place orders." -ForegroundColor Red
  Write-Host "Add a line SECRET_KEY=<value> with a value from:" -ForegroundColor Red
  Write-Host "  python -c `"import secrets; print(secrets.token_urlsafe(48))`"" -ForegroundColor Yellow
  Write-Host "Everyone is signed out, and 2FA must be set up again:" -ForegroundColor Red
  Write-Host "  python -m app.users reset-password <email> --disable-2fa" -ForegroundColor Yellow
  exit 1
}

# MetaTrader 5: prices and orders need the terminal open and logged in to the account in .env.
if (-not (Get-Process terminal64 -ErrorAction SilentlyContinue)) {
  $mt5 = Get-EnvValue 'MT5_PATH'
  if (-not $mt5) { $mt5 = 'C:\Program Files\MetaTrader 5\terminal64.exe' }
  if (Test-Path $mt5) {
    Start-Process $mt5
    Write-Host "  MetaTrader 5    opened - check it is logged in to $(Get-EnvValue 'MT5_LOGIN') with Algo Trading on" -ForegroundColor Yellow
  } else {
    Write-Host "  MetaTrader 5    not found ($mt5): prices and orders wait until it is open" -ForegroundColor Yellow
  }
}

$mt5uv = 'run --extra mt5'
Start-Component 'redis' 'GarnetServer' 'powershell.exe' `
  '-NoProfile -ExecutionPolicy Bypass -File scripts/dev-redis.ps1' $backend
Wait-Until { Test-Port 6379 } 120 'Redis'

Start-Component 'api' 'app.main:app' 'uv' "$mt5uv uvicorn app.main:app --port 8000" $backend
Start-Component 'live' 'app.data.live mt5' 'uv' "$mt5uv python -m app.data.live mt5" $backend
Start-Component 'signals' 'app.signals.worker' 'uv' "$mt5uv python -m app.signals.worker" $backend
Start-Component 'celery-worker' 'celery_app worker' 'uv' `
  "$mt5uv celery -A app.workers.celery_app worker --pool=solo" $backend
Start-Component 'celery-beat' 'celery_app beat' 'uv' `
  "$mt5uv celery -A app.workers.celery_app beat --schedule=.data/celerybeat-schedule" $backend
if (Get-EnvValue 'TELEGRAM_BOT_TOKEN') {
  Start-Component 'telegram' 'app.notifications.bot' 'uv' "$mt5uv python -m app.notifications.bot" $backend
}
if ($NoExecution) {
  Write-Host "  execution       skipped (-NoExecution): no orders will be sent" -ForegroundColor Yellow
} else {
  Start-Component 'execution' 'app.execution.worker' 'uv' "$mt5uv python -m app.execution.worker" $backend
}
Start-Component 'frontend' 'scripts/dev-server.js' 'node' 'scripts/dev-server.js' $root

Wait-Until { Test-Port 8000 } 90 'The API'
Wait-Until { Test-Port 5173 } 30 'The frontend'
Start-Process 'http://localhost:5173'
Write-Host "Ready: http://localhost:5173   (logs: $logs)" -ForegroundColor Cyan
