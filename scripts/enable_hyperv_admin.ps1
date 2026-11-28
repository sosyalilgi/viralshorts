# TEK SEFERLİK — Yönetici olarak çalıştırılmalı.
# Hyper-V + yönetim araçlarını etkinleştirir ve durumu raporlar.
# Bu betik yalnızca Windows özelliğini açar; proje kodunu değiştirmez.

$ErrorActionPreference = "Stop"
$id = [Security.Principal.WindowsIdentity]::GetCurrent()
$pr = New-Object Security.Principal.WindowsPrincipal($id)
if (-not $pr.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Host "HATA: Yönetici olarak çalıştır. Başlat > PowerShell > sağ tık > Yönetici olarak çalıştır." -ForegroundColor Red
    exit 1
}

Write-Host "Hyper-V etkinleştiriliyor..."
$features = @(
    "Microsoft-Hyper-V-All",
    "HypervisorPlatform",
    "VirtualMachinePlatform"
)
foreach ($f in $features) {
    $state = (Get-WindowsOptionalFeature -Online -FeatureName $f -ErrorAction SilentlyContinue).State
    if ($state -ne "Enabled") {
        Write-Host "  -> $f : $state  [etkinleştiriliyor]"
        Enable-WindowsOptionalFeature -Online -FeatureName $f -All -NoRestart | Out-Null
    } else {
        Write-Host "  -> $f : zaten Enabled"
    }
}

Write-Host "`nDURUM:"
foreach ($f in $features) {
    $state = (Get-WindowsOptionalFeature -Online -FeatureName $f -ErrorAction SilentlyContinue).State
    Write-Host "  $f = $state"
}
Write-Host "`nvmms.exe = $(Test-Path 'C:\Windows\System32\vmms.exe')"
Write-Host "`nYENİDEN BAŞLATMAN GEREKİYOR. Sonra bana 'tamam' de, VM kurulumuna devam edeyim." -ForegroundColor Yellow
