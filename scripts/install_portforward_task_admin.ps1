# ONE-TIME — Yonetici PowerShell'de calistir.
# PC acilinca FreeLLMAPI port-forward'u otomatik gunceller
# (Default Switch IP'si her reboot'ta degistigi icin gerekli).

$ErrorActionPreference = "Stop"
$id = [Security.Principal.WindowsIdentity]::GetCurrent()
$pr = New-Object Security.Principal.WindowsPrincipal($id)
if (-not $pr.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Host "ERROR: Run as Administrator." -ForegroundColor Red
    exit 1
}

$script = Join-Path $PSScriptRoot "forward_freellm_admin.ps1"
$action = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$script`""
$trigger = New-ScheduledTaskTrigger -AtStartup
$principal = New-ScheduledTaskPrincipal -UserId "SYSTEM" -LogonType ServiceAccount -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 2)

Register-ScheduledTask -TaskName "ViralShorts-PortForward" `
    -Action $action -Trigger $trigger -Principal $principal `
    -Settings $settings -Force | Out-Null

Write-Host "GOREV_KURULDU: ViralShorts-PortForward (AtStartup)"
Get-ScheduledTask -TaskName "ViralShorts-PortForward" | Select-Object TaskName,State | Format-Table -AutoSize
