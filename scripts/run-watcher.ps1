# Runs `clipbot watch` in the background, for the Windows scheduled task "clipbot-watch"
# (scripts/install-watcher-task.ps1). Output goes to logs/watch.out and logs/watch.err, as before.
# The task starts this at logon; this script starts the watcher again a minute after it exits, so the
# watcher no longer depends on the Claude app. (Task Scheduler's own restart only covers a task that
# fails to start, not a process that exits.) Stopping the task ends this script; stop the task first,
# then clipbot, or this script starts clipbot again.
$ErrorActionPreference = 'Continue'  # never let a harmless stderr line from taskkill end the script
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

# Same PATH a fresh terminal gets (winget's ffmpeg lives on the user PATH).
$env:Path = [Environment]::GetEnvironmentVariable('Path', 'Machine') + ';' + [Environment]::GetEnvironmentVariable('Path', 'User')
$env:PYTHONIOENCODING = 'utf-8'
$env:PYTHONUTF8 = '1'
New-Item -ItemType Directory -Force -Path (Join-Path $root 'logs') | Out-Null
$exits = Join-Path $root 'logs\watch-restarts.log'

function Stop-OtherWatchers {
    # Only one watcher at a time: stop any other `clipbot watch` (e.g. one started by hand), with its workers.
    Get-CimInstance Win32_Process -Filter "Name='clipbot.exe' or Name='python.exe'" |
        Where-Object { $_.CommandLine -match 'clipbot' -and $_.CommandLine -match ' watch' } |
        ForEach-Object { & cmd.exe /c "taskkill /PID $($_.ProcessId) /T /F >nul 2>&1" }
}

function Start-PotServer {
    # YouTube PO-token server for yt-dlp's bgutil plugin (user OK 2026-12-08, after YouTube bot-checked this
    # IP). Built from github.com/Brainicism/bgutil-ytdlp-pot-provider at the plugin's version; see README.
    # Started once and again whenever it isn't answering; the plugin finds it on 127.0.0.1:4416.
    $server = if ($env:BGUTIL_SERVER) { $env:BGUTIL_SERVER } else { 'C:\hustle\bgutil-pot\server' }
    $main = Join-Path $server 'build\main.js'
    if (-not (Test-Path $main)) { return }
    try { Invoke-RestMethod -Uri 'http://127.0.0.1:4416/ping' -TimeoutSec 3 | Out-Null; return } catch { }
    $node = (Get-Command node -ErrorAction SilentlyContinue).Source
    if (-not $node) { return }
    Start-Process -FilePath $node -ArgumentList 'build\main.js' -WorkingDirectory $server -WindowStyle Hidden `
        -RedirectStandardOutput (Join-Path $root 'logs\pot-server.out') -RedirectStandardError (Join-Path $root 'logs\pot-server.err') | Out-Null
}

while ($true) {
    Start-PotServer
    Stop-OtherWatchers
    $p = Start-Process -FilePath (Join-Path $root '.venv\Scripts\clipbot.exe') -ArgumentList 'watch' `
        -WorkingDirectory $root -WindowStyle Hidden -RedirectStandardOutput (Join-Path $root 'logs\watch.out') `
        -RedirectStandardError (Join-Path $root 'logs\watch.err') -PassThru
    $p.WaitForExit()
    $stamp = Get-Date -Format 'yyyy-MM-dd HH:mm:ss'
    Add-Content -Path $exits -Encoding utf8 -Value "$stamp clipbot watch exited with code $($p.ExitCode); starting again in 60s"
    Copy-Item (Join-Path $root 'logs\watch.err') (Join-Path $root 'logs\watch.err.prev') -Force -ErrorAction SilentlyContinue
    Start-Sleep -Seconds 60
}
