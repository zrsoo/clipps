# Registers the Windows scheduled task "clipbot-watch" for the current user: it starts `clipbot watch`
# (scripts/run-watcher.ps1) at logon, restarts it when it fails, never times out and keeps running on battery.
# Re-run to update the task. No admin rights needed.
#
#   restart:     Stop-ScheduledTask clipbot-watch; Start-ScheduledTask clipbot-watch
#   stop for now: Stop-ScheduledTask clipbot-watch; Stop-Process -Name clipbot   (starts again at the next logon;
#                stopping the task alone leaves clipbot running)
#   turn off:    Disable-ScheduledTask clipbot-watch  (Enable-ScheduledTask to turn it back on)
#   remove:      Unregister-ScheduledTask clipbot-watch -Confirm:$false
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$script = Join-Path $root 'scripts\run-watcher.ps1'
$user = "$env:USERDOMAIN\$env:USERNAME"

$action = New-ScheduledTaskAction -Execute 'powershell.exe' -WorkingDirectory $root `
    -Argument "-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$script`""
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
    -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName 'clipbot-watch' -Description 'clipbot live watcher (C:\hustle\clipps, scripts/run-watcher.ps1)' `
    -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Force | Out-Null
Get-ScheduledTask -TaskName 'clipbot-watch' | Select-Object TaskName, State
