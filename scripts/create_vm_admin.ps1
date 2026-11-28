# ONE-TIME — run in Administrator PowerShell.
# ONE-TIME infra helper: creates the shared Ubuntu VM (name kept for compatibility).
# VM: 8 GB RAM, 4 vCPU, 80 GB dynamic disk, Default Switch (NAT).

$ErrorActionPreference = "Stop"
$id = [Security.Principal.WindowsIdentity]::GetCurrent()
$pr = New-Object Security.Principal.WindowsPrincipal($id)
if (-not $pr.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Host "ERROR: Run as Administrator." -ForegroundColor Red
    exit 1
}

$VM_NAME  = "ShortStube-Dokploy"
$VM_PATH  = "C:\Users\ferha\OneDrive\Desktop\opencode projeler\shortstube-vm"
$ISO_URL  = "https://releases.ubuntu.com/24.04/ubuntu-24.04.5-live-server-amd64.iso"
$ISO_PATH = Join-Path $VM_PATH "ubuntu-24.04.5-live-server-amd64.iso"
$VHD_PATH = Join-Path $VM_PATH "$VM_NAME.vhdx"

New-Item -ItemType Directory -Force -Path $VM_PATH | Out-Null

# 1) Download ISO if missing
if (-not (Test-Path $ISO_PATH)) {
    Write-Host "Downloading Ubuntu ISO (~2.8 GB)..."
    Invoke-WebRequest -Uri $ISO_URL -OutFile $ISO_PATH -UseBasicParsing
}
Write-Host "ISO ready: $ISO_PATH"

# 2) Default Switch (NAT)
$switch = Get-VMSwitch -Name "Default Switch" -ErrorAction SilentlyContinue
if (-not $switch) {
    Write-Host "Default Switch not found, creating it..."
    $switch = New-VMSwitch -Name "Default Switch" -SwitchType Internal
}
Write-Host "Switch: $($switch.Name)"

# 3) Remove existing VM (idempotent)
if (Get-VM -Name $VM_NAME -ErrorAction SilentlyContinue) {
    Write-Host "Existing VM found, removing..."
    Stop-VM -Name $VM_NAME -Force -ErrorAction SilentlyContinue
    Remove-VM -Name $VM_NAME -Force
    if (Test-Path $VHD_PATH) { Remove-Item $VHD_PATH -Force }
}

# 4) Create VM
Write-Host "Creating VM..."
New-VM -Name $VM_NAME `
    -MemoryStartupBytes 8GB `
    -Generation 2 `
    -NewVHDPath $VHD_PATH `
    -NewVHDSizeBytes 80GB `
    -Path $VM_PATH `
    -SwitchName $switch.Name | Out-Null

Set-VM -Name $VM_NAME -ProcessorCount 4
Set-VM -Name $VM_NAME -DynamicMemory -MemoryMinimumBytes 4GB -MemoryMaximumBytes 8GB
Set-VMMemory -VMName $VM_NAME -StartupBytes 8GB
Set-VMProcessor -VMName $VM_NAME -ExposeVirtualizationExtensions $true

# 5) Boot from DVD
Add-VMDvdDrive -VMName $VM_NAME -Path $ISO_PATH
Set-VMFirmware -VMName $VM_NAME -FirstBootDevice (Get-VMDvdDrive -VMName $VM_NAME)
Set-VMFirmware -VMName $VM_NAME -EnableSecureBoot Off

# 6) Auto start when host boots
Set-VM -Name $VM_NAME -AutomaticStartAction Start -AutomaticStartDelay 30
Set-VM -Name $VM_NAME -AutomaticStopAction Save

Start-VM -Name $VM_NAME

Write-Host "`nVM CREATED AND STARTED: $VM_NAME" -ForegroundColor Green
Write-Host "RAM=8GB (dynamic 4-8), CPU=4, Disk=80GB, Switch=Default Switch"
Write-Host "`nNEXT: Install Ubuntu. Hyper-V Manager > VM > Connect."
Write-Host "Username: ubuntu, Password: ubuntu (or your choice - tell me)."
Write-Host "On the SSH screen, CHECK 'Install OpenSSH server'."
Write-Host "When install finishes, tell me 'Ubuntu ready' - I will do the rest over SSH." -ForegroundColor Yellow
