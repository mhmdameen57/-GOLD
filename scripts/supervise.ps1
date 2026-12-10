# Keeps one platform process running (R4): when it exits, for any reason, it is started again
# after 5 s, doubling to 60 s while it keeps failing (back to 5 s once it has run for 10 min).
# start-all.ps1 runs one hidden copy per service; stop-all.ps1 ends the copy and its process
# together (its command line carries the service's pattern, and taskkill /T takes the tree).
#
# Logs in -Logs: <name>.out.log / <name>.err.log for the current run, the previous run's kept as
# <name>.*.prev.log (the crash that caused a restart), and every exit in <name>.supervisor.log.
param(
  [Parameter(Mandatory)] [string]$Name,
  [Parameter(Mandatory)] [string]$Exe,
  [Parameter(Mandatory)] [string]$Arguments,
  [Parameter(Mandatory)] [string]$Dir,
  [Parameter(Mandatory)] [string]$Logs
)
$ErrorActionPreference = 'Continue'
$out = Join-Path $Logs "$Name.out.log"
$err = Join-Path $Logs "$Name.err.log"
$journal = Join-Path $Logs "$Name.supervisor.log"

function Write-Journal([string]$text) {
  Add-Content -Path $journal -Encoding utf8 -Value ("{0:yyyy-MM-dd HH:mm:ss}  {1}" -f (Get-Date), $text)
}

$delay = 5
while ($true) {
  foreach ($log in @($out, $err)) {
    if (Test-Path $log) { Move-Item -Force $log ($log -replace '\.log$', '.prev.log') }
  }
  $started = Get-Date
  try {
    $p = Start-Process -FilePath $Exe -ArgumentList $Arguments -WorkingDirectory $Dir `
      -NoNewWindow -PassThru -RedirectStandardOutput $out -RedirectStandardError $err
    $null = $p.Handle  # keeps the handle open, or ExitCode is empty after the exit
    Write-Journal "started pid $($p.Id)"
    $p.WaitForExit()
    $code = $p.ExitCode
  } catch {
    $code = "not started: $($_.Exception.Message)"
  }
  if (((Get-Date) - $started).TotalMinutes -ge 10) { $delay = 5 }
  Write-Journal "exited ($code); restarting in $delay s"
  Start-Sleep -Seconds $delay
  $delay = [Math]::Min($delay * 2, 60)
}
