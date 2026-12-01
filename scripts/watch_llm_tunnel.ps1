# Kullanıcı seviyesi reverse-SSH tünel gözcüsü (yönetici izni gerektirmez).
# Oturum açılışında HKCU\...\Run ile başlar; tünel ölürse 60 sn içinde yeniden açar.
$ErrorActionPreference = 'Continue'
$pyw = 'C:\Python315\pythonw.exe'
if (-not (Test-Path $pyw)) { $pyw = (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source }
$repo = Split-Path -Parent $PSScriptRoot
$tunnel = Join-Path (Split-Path -Parent $repo) 'shortstube\scripts\win_llm_reverse_tunnel.py'

while ($true) {
  $alive = @(Get-CimInstance Win32_Process | Where-Object {
    $_.Name -match '^python' -and $_.CommandLine -like '*win_llm_reverse_tunnel*'
  })
  if ($alive.Count -eq 0 -and (Test-Path $pyw) -and (Test-Path $tunnel)) {
    Start-Process -FilePath $pyw -ArgumentList @($tunnel) -WindowStyle Hidden | Out-Null
  }
  Start-Sleep -Seconds 60
}
