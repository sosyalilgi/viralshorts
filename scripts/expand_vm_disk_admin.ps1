# ONE-TIME — run in Administrator PowerShell.
# ONE-TIME infra helper: expands the shared VM disk (name kept for compatibility).
# The VM must be STOPPED first (we stop it here automatically).

$ErrorActionPreference = "Stop"
$id = [Security.Principal.WindowsIdentity]::GetCurrent()
$pr = New-Object Security.Principal.WindowsPrincipal($id)
if (-not $pr.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Host "ERROR: Run as Administrator." -ForegroundColor Red
    exit 1
}

$VM_NAME = "ShortStube-Dokploy"
$vm = Get-VM -Name $VM_NAME -ErrorAction Stop

Write-Host "Stopping VM..."
if ($vm.State -ne 'Off') {
    Stop-VM -Name $VM_NAME -Force -ErrorAction SilentlyContinue
    Start-Sleep -Seconds 5
}

$vhd = (Get-VMHardDiskDrive -VMName $VM_NAME).Path
Write-Host "VHD: $vhd"
$current = (Get-VHD -Path $vhd).FileSize / 1GB
Write-Host ("Current size: {0:N1} GB" -f $current)

Write-Host "Resizing to 120 GB..."
Resize-VHD -Path $vhd -SizeBytes 120GB

$new = (Get-VHD -Path $vhd).Size / 1GB
Write-Host ("New size: {0:N1} GB" -f $new)

Start-VM -Name $VM_NAME
Write-Host "VM started. Now in Ubuntu, extend the partition with:"
Write-Host "  sudo growpart /dev/sda 1"
Write-Host "  sudo resize2fs /dev/sda1"
Write-Host "Or just reboot - cloud-init may auto-grow it." -ForegroundColor Yellow
