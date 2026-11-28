Get-ScheduledTask | Where-Object { $_.TaskName -like 'AutoShorts-*' } | Unregister-ScheduledTask -Confirm:$false -ErrorAction SilentlyContinue
Write-Host "All AutoShorts scheduled tasks removed."
