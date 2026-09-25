# Local Redis for Windows development without Docker/WSL: Microsoft Garnet (Redis protocol,
# pub/sub, GETDEL...) on 127.0.0.1:6379, running on a portable .NET 8 runtime. Both live in
# backend/.data (git-ignored). Development only - production uses the redis:7 container.
#
#   powershell -File scripts/dev-redis.ps1          # first run downloads ~85 MB
param([int]$Port = 6379)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

$data = Join-Path $PSScriptRoot '..\.data' | Resolve-Path
$dotnet = Join-Path $data 'dotnet'
$garnet = Join-Path $data 'garnet'
$garnetVersion = 'v2.1.8'

if (-not (Test-Path (Join-Path $dotnet 'dotnet.exe'))) {
  $installer = Join-Path $env:TEMP 'dotnet-install.ps1'
  Invoke-WebRequest 'https://dot.net/v1/dotnet-install.ps1' -OutFile $installer
  & $installer -Runtime dotnet -Channel 8.0 -InstallDir $dotnet -NoPath
  Remove-Item $installer
}

$server = Join-Path $garnet 'net8.0\GarnetServer.exe'
if (-not (Test-Path $server)) {
  New-Item -ItemType Directory -Force $garnet | Out-Null
  $zip = Join-Path $garnet 'garnet.zip'
  Invoke-WebRequest "https://github.com/microsoft/garnet/releases/download/$garnetVersion/win-x64-based-readytorun.zip" -OutFile $zip
  Expand-Archive $zip -DestinationPath $garnet -Force
  Remove-Item $zip
}

$env:DOTNET_ROOT = $dotnet
Write-Host "Garnet (Redis-compatible) on 127.0.0.1:$Port - development only"
# Lua is needed by Celery's Redis transport.
& $server --bind 127.0.0.1 --port $Port --lua
