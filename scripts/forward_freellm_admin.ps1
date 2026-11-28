# ONE-TIME — yönetici PowerShell'de çalıştır.
# FreeLLMAPI (127.0.0.1:31415) Hyper-V ağına açılır.
# Default Switch IP'si reboot'ta değişebildiğinden Host IP'si OTOMATIK algılanır.
# viralshorts bağımsız çalışır; bu kural VM'in LLM erişimi içindir.

$ErrorActionPreference = "Stop"
$id = [Security.Principal.WindowsIdentity]::GetCurrent()
$pr = New-Object Security.Principal.WindowsPrincipal($id)
if (-not $pr.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Host "ERROR: Run as Administrator." -ForegroundColor Red
    exit 1
}

$adapter = Get-NetAdapter | Where-Object { $_.InterfaceDescription -like '*Hyper-V*' -or $_.Name -like '*vSwitch*' } | Select-Object -First 1
if (-not $adapter) { throw "Hyper-V Default Switch adapter bulunamadi." }
$hostIp = (Get-NetIPAddress -InterfaceIndex $adapter.InterfaceIndex -AddressFamily IPv4 | Select-Object -First 1).IPAddress
Write-Host "Host IP (Default Switch): $hostIp"

netsh interface portproxy delete v4tov4 listenport=31415 listenaddress=$hostIp 2>$null | Out-Null
netsh interface portproxy add v4tov4 `
    listenport=31415 listenaddress=$hostIp `
    connectport=31415 connectaddress=127.0.0.1

$ruleName = "FreeLLMAPI-HyperV-31415"
Remove-NetFireWallRule -DisplayName $ruleName -ErrorAction SilentlyContinue | Out-Null
$subnet = "$($hostIp.Substring(0, $hostIp.LastIndexOf('.'))).0/24"
New-NetFireWallRule -DisplayName $ruleName `
    -Direction Inbound -Protocol TCP -LocalPort 31415 `
    -RemoteAddress $subnet -Action Allow | Out-Null

Write-Host "`nPORTFORWARD_OK ($hostIp -> 127.0.0.1:31415)"
netsh interface portproxy show v4tov4
