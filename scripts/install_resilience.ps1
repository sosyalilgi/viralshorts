# Açılış sonrası self-healing görevlerini kurar (idempotent).
# Çalıştır: powershell -ExecutionPolicy Bypass -File .\scripts\install_resilience.ps1

$root = Split-Path -Parent $PSScriptRoot
$pythonw = Join-Path $root "venv\Scripts\pythonw.exe"
$resilience = Join-Path $root "modules\resilience.py"

if (-not (Test-Path $pythonw)) { throw "pythonw.exe bulunamadı: $pythonw" }
if (-not (Test-Path $resilience)) { throw "resilience.py bulunamadı: $resilience" }

$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 5) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)

# 1) Açılış / oturum açılınca bir kez: webapp + tünel + router + görevler.
$bootAction = New-ScheduledTaskAction -Execute $pythonw -Argument "`"$resilience`" --boot" -WorkingDirectory $root
$logonTrigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME

# AtStartup yönetici hak ister; yetki yoksa oturum açılışını tetikleyici olarak kullan.
try {
  $startupTrigger = New-ScheduledTaskTrigger -AtStartup
  Register-ScheduledTask -TaskName "AutoShorts-Boot-Restore" `
    -Action $bootAction -Trigger @($logonTrigger, $startupTrigger) `
    -Settings $settings -Principal $principal -Force -ErrorAction Stop | Out-Null
  Write-Host "AutoShorts-Boot-Restore: AtLogOn + AtStartup"
} catch {
  Register-ScheduledTask -TaskName "AutoShorts-Boot-Restore" `
    -Action $bootAction -Trigger $logonTrigger `
    -Settings $settings -Principal $principal -Force | Out-Null
  Write-Host "AutoShorts-Boot-Restore: AtLogOn (AtStartup için yönetici gerekli)"
}

# 2) Her 5 dakika: ayakta mı? değilse onar.
$healthAction = New-ScheduledTaskAction -Execute $pythonw -Argument "`"$resilience`" --repair" -WorkingDirectory $root
$healthTrigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5)
Register-ScheduledTask -TaskName "AutoShorts-Health-Watchdog" `
  -Action $healthAction -Trigger $healthTrigger `
  -Settings $settings -Principal $principal -Force | Out-Null
Write-Host "AutoShorts-Health-Watchdog: her 5 dk"

Get-ScheduledTask -TaskName 'AutoShorts-*' | Select-Object TaskName,State | Format-Table -AutoSize
