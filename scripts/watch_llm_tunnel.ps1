# User-level LLM chain watchdog (no admin rights needed).
# Registered in HKCU Run so it starts at logon. Checks BOTH ends of the chain:
#   1) FreeLLMAPI listening on 127.0.0.1:31415 (UWP app may silently exit)
#   2) reverse-SSH tunnel process (VM 31416 -> Windows 31415)
$ErrorActionPreference = 'Continue'
$pyw = 'C:\Python315\python.exe'
if (-not (Test-Path $pyw)) { $pyw = (Get-Command python.exe -ErrorAction SilentlyContinue).Source }
$repo = Split-Path -Parent $PSScriptRoot
$tunnel = Join-Path (Split-Path -Parent $repo) 'shortstube\scripts\win_llm_reverse_tunnel.py'
$tunnelLog = Join-Path (Split-Path -Parent (Split-Path -Parent $tunnel)) '.mp\llm_tunnel.log'
$launcher = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Startup\FreeLLMAPI.lnk'
$log = Join-Path $repo '.mp\tunnel_watchdog.log'
# Tünel, shared VM SSH key'yi VM_SSH_KEY env'inden okur. Key'i repoya koymayız;
# bu projenin .env dosyasindan alip child process'e aktaririz.
if (-not $env:VM_SSH_KEY) {
  $envFile = Join-Path $repo '.env'
  if (Test-Path $envFile) {
    $keyLine = Get-Content $envFile | Where-Object { $_ -match '^VM_SSH_KEY=' } | Select-Object -First 1
    if ($keyLine) {
      $env:VM_SSH_KEY = $keyLine.Substring($keyLine.IndexOf('=') + 1).Trim().Trim('"')
    }
  }
}
if (-not (Test-Path (Split-Path -Parent $log))) { New-Item -ItemType Directory -Force -Path (Split-Path -Parent $log) | Out-Null }
function Write-Watch($message) {
  Add-Content -Path $log -Value ("[" + (Get-Date -Format 'yyyy-MM-dd HH:mm:ss') + "] " + $message) -ErrorAction SilentlyContinue
}

Write-Watch "watchdog started pyw=$pyw tunnel=$tunnel ssh_key_exists=$(Test-Path $env:VM_SSH_KEY)"
while ($true) {
  try {
    # --- FreeLLMAPI health: it must listen on loopback for the tunnel upstream ---
    $api = @(Get-NetTCPConnection -LocalPort 31415 -State Listen -ErrorAction SilentlyContinue |
      Where-Object { $_.LocalAddress -eq '127.0.0.1' })
    if ($api.Count -eq 0) {
      Write-Watch "FreeLLMAPI down (127.0.0.1:31415 not listening)"
      if (Test-Path $launcher) {
        Start-Process -FilePath $launcher | Out-Null
        Write-Watch "FreeLLMAPI relaunched"
      } else {
        Write-Watch "FreeLLMAPI launcher missing: $launcher"
      }
    }

    # --- Tunnel process health ---
    $alive = @(Get-CimInstance Win32_Process | Where-Object {
      $_.Name -match '^python' -and $_.CommandLine -like '*win_llm_reverse_tunnel*'
    })
    # Süreç ayakta olsa bile tünel kurulamayabiliyor (key yolu yanlışsa).
    # Son satırlarda başarılı forward yoksa tüneli yeniden başlat.
    $recent = @(Get-Content $tunnelLog -Tail 8 -ErrorAction SilentlyContinue)
    $tunnelBroken = ($recent.Count -gt 0 -and -not ($recent -match 'reverse forward aktif'))
    Write-Watch "check api=$($api.Count) tunnel=$($alive.Count) broken=$tunnelBroken"
    if ($alive.Count -eq 0 -or $tunnelBroken) {
      if (-not (Test-Path $pyw)) { Write-Watch "pythonw missing: $pyw" }
      elseif (-not (Test-Path $tunnel)) { Write-Watch "tunnel script missing: $tunnel" }
      elseif (-not (Test-Path $env:VM_SSH_KEY)) { Write-Watch "VM_SSH_KEY missing: $env:VM_SSH_KEY" }
      else {
        foreach ($proc in $alive) { Stop-Process -Id $proc.ProcessId -Force -ErrorAction SilentlyContinue }
        Start-Sleep -Seconds 2
        Start-Process -FilePath $pyw -ArgumentList ('"' + $tunnel + '"') -WindowStyle Hidden | Out-Null
        Write-Watch "tunnel restarted"
      }
    }
  } catch {
    Write-Watch ("error: " + $_.Exception.Message)
  }
  Start-Sleep -Seconds 60
}
