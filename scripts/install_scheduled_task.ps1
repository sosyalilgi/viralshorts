# Installs one Windows Scheduled Task per UTC publishing slot.
# Run from PowerShell:  .\scripts\install_scheduled_task.ps1

$root = Split-Path -Parent $PSScriptRoot
$envFile = Join-Path $root ".env"
$python = Join-Path $root "venv\Scripts\python.exe"
$pythonw = Join-Path $root "venv\Scripts\pythonw.exe"
$scheduler = Join-Path $root "scheduler.py"

if (-not (Test-Path $python)) { throw "Python venv not found: $python" }
if (-not (Test-Path $scheduler)) { throw "scheduler.py not found: $scheduler" }

# Remove the old single-slot task if present.
Unregister-ScheduledTask -TaskName "AutoShorts-Daily" -Confirm:$false -ErrorAction SilentlyContinue

$utcTimes = @("00:00", "06:00", "12:00", "18:00")
if (Test-Path $envFile) {
    $line = Get-Content $envFile | Where-Object { $_ -match '^SCHEDULE_TIMES=' } | Select-Object -First 1
    if ($line) {
        $utcTimes = ($line -split '=', 2)[1].Split(',') | ForEach-Object { $_.Trim() } | Where-Object { $_ }
    }
}

for ($i = 0; $i -lt $utcTimes.Count; $i++) {
    $parts = $utcTimes[$i].Split(':')
    $hour = [int]$parts[0]
    $minute = [int]$parts[1]

    $today = [datetime]::UtcNow.Date
    $utcDt = [datetime]::new($today.Year, $today.Month, $today.Day, $hour, $minute, 0, [DateTimeKind]::Utc)
    $localDt = [TimeZoneInfo]::ConvertTime($utcDt, [TimeZoneInfo]::Local)

    $taskName = "AutoShorts-Slot-$i"
    $actionArgs = "`"$scheduler`" --once --slot $i"

    $action = New-ScheduledTaskAction -Execute $pythonw -Argument $actionArgs -WorkingDirectory $root
    $trigger = New-ScheduledTaskTrigger -Daily -At $localDt
    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Hours 3)
    $principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited

    Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Force | Out-Null

    Write-Host "Installed $taskName at $($utcTimes[$i]) UTC = $($localDt.ToString('yyyy-MM-dd HH:mm')) local"
}

# Watchdog: every 10 minutes, make sure the local FreeLLMAPI router is running.
$watchAction = New-ScheduledTaskAction -Execute $pythonw -Argument "`"$scheduler`" --ensure-llm" -WorkingDirectory $root
$watchTrigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 10)
$watchSettings = New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 5)
Register-ScheduledTask -TaskName "AutoShorts-LLM-Watchdog" -Action $watchAction -Trigger $watchTrigger -Settings $watchSettings -Principal $principal -Force | Out-Null
Write-Host "Installed AutoShorts-LLM-Watchdog (every 10 min)"

# Upload retry watchdog: every 30 minutes, re-verify and retry failed uploads.
$retryAction = New-ScheduledTaskAction -Execute $pythonw -Argument "`"$scheduler`" --retry-uploads" -WorkingDirectory $root
$retryTrigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(2) -RepetitionInterval (New-TimeSpan -Minutes 30)
$retrySettings = New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 25)
Register-ScheduledTask -TaskName "AutoShorts-Upload-Retry" -Action $retryAction -Trigger $retryTrigger -Settings $retrySettings -Principal $principal -Force | Out-Null
Write-Host "Installed AutoShorts-Upload-Retry (every 30 min)"

Write-Host "Check: Get-ScheduledTask | Where-Object TaskName -like 'AutoShorts-*'"
Write-Host "Remove all: Get-ScheduledTask | Where-Object TaskName -like 'AutoShorts-*' | Unregister-ScheduledTask -Confirm:`$false"
