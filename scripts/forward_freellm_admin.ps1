# ONE-TIME — run in Administrator PowerShell.
# FreeLLMAPI (127.0.0.1:31415) i Hyper-V agina acar.
# Default Switch IP'si her reboot'ta degisebildiginden Host IP'si OTOMATIK algilanir.

$ErrorActionPreference = "Stop"
$id = [Security.Principal.WindowsIdentity]::GetCurrent()
$pr = New-Object Security.Principal.WindowsPrincipal($id)
if (-not $pr.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Host "ERROR: Run as Administrator." -ForegroundColor Red
    exit 1
}

# Hyper-V Default Switch IPv4 adresini otomatik bul
$adapter = Get-NetAdapter | Where-Object { $_.InterfaceDescription -like '*Hyper-V*' -or $_.Name -like '*vSwitch*' } | Select-Object -First 1
if (-not $adapter) { throw "Hyper-V Default Switch adapter bulunamadi." }
$hostIp = (Get-NetIPAddress -InterfaceIndex $adapter.InterfaceIndex -AddressFamily IPv4 | Select-Object -First 1).IPAddress
Write-Host "Host IP (Default Switch): $hostIp"

# Eski kurali temizle
netsh interface portproxy delete v4tov4 listenport=31415 listenaddress=$hostIp 2>$null | Out-Null

# Yeni kural: <hostIp>:31415 -> 127.0.0.1:31415
netsh interface portproxy add v4tov4 `
    listenport=31415 listenaddress=$hostIp `
    connectport=31415 connectaddress=127.0.0.1

# Firewall kurali (Hyper-V agi icin)
$ruleName = "FreeLLMAPI-HyperV-31415"
Remove-NetFireWallRule -DisplayName $ruleName -ErrorAction SilentlyContinue | Out-Null
$subnet = "$($hostIp.Substring(0, $hostIp.LastIndexOf('.'))).0/24"
New-NetFireWallRule -DisplayName $ruleName `
    -Direction Inbound -Protocol TCP -LocalPort 31415 `
    -RemoteAddress $subnet -Action Allow | Out-Null

Write-Host "`nPORTFORWARD_OK ($hostIp -> 127.0.0.1:31415)"
netsh interface portproxy show v4tov4
