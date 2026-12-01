# User-level reverse-SSH tunnel watchdog (no admin rights needed).
# Registered in HKCU Run so it starts at logon; restarts the tunnel if it dies.
$ErrorActionPreference = 'Continue'
$pyw = 'C:\Python315\python.exe'
if (-not (Test-Path $pyw)) { $pyw = (Get-Command python.exe -ErrorAction SilentlyContinue).Source }
$repo = Split-Path -Parent $PSScriptRoot
$tunnel = Join-Path (Split-Path -Parent $repo) 'shortstube\scripts\win_llm_reverse_tunnel.py'
$log = Join-Path $repo '.mp\tunnel_watchdog.log'
if (-not (Test-Path (Split-Path -Parent $log))) { New-Item -ItemType Directory -Force -Path (Split-Path -Parent $log) | Out-Null }
function Write-Watch($message) {
  Add-Content -Path $log -Value ("[" + (Get-Date -Format 'yyyy-MM-dd HH:mm:ss') + "] " + $message) -ErrorAction SilentlyContinue
}

Write-Watch "watchdog started pyw=$pyw tunnel=$tunnel"
while ($true) {
  try {
    $alive = @(Get-CimInstance Win32_Process | Where-Object {
      $_.Name -match '^python' -and $_.CommandLine -like '*win_llm_reverse_tunnel*'
    })
    Write-Watch "check alive=$($alive.Count)"
    if ($alive.Count -eq 0) {
      if (-not (Test-Path $pyw)) { Write-Watch "pythonw missing: $pyw" }
      elseif (-not (Test-Path $tunnel)) { Write-Watch "tunnel script missing: $tunnel" }
      else {
        Start-Process -FilePath $pyw -ArgumentList ('"' + $tunnel + '"') -WindowStyle Hidden | Out-Null
        Write-Watch "tunnel started"
      }
    }
  } catch {
    Write-Watch ("error: " + $_.Exception.Message)
  }
  Start-Sleep -Seconds 60
}
