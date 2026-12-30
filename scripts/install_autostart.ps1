<#
.SYNOPSIS
  Non-admin Windows Task Scheduler installer for LeapFar silent single-window auto-start on PC reboot/logon.
.DESCRIPTION
  Registers a per-user Scheduled Task executing windowless `pythonw.exe autostart_watchdog.py` directly
  (ZERO cmd.exe / PowerShell console flashes!) with:
    - ONLOGON trigger (20-second startup delay)
    - 10-minute silent keep-alive trigger (`pythonw.exe` exits in 1ms via kernel mutex if already running)
    - Restart-on-failure policy (3 retries, 1-minute interval)
.EXAMPLE
  powershell -ExecutionPolicy Bypass -File .\scripts\install_autostart.ps1
#>
param(
    [int]$DelaySeconds = 20
)

$ErrorActionPreference = "Stop"
$RepoDir = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$PythonW = Join-Path $RepoDir ".venv\Scripts\pythonw.exe"
$WatchdogPy = Join-Path $RepoDir "autostart_watchdog.py"
if (-not (Test-Path $PythonW)) {
    throw "Missing windowless pythonw.exe at $PythonW"
}
if (-not (Test-Path $WatchdogPy)) {
    throw "Missing autostart_watchdog.py at $WatchdogPy"
}

$TaskName = "LeapFar_ReactiveSniper_KeepAlive"
$Action = New-ScheduledTaskAction `
    -Execute $PythonW `
    -Argument "`"$WatchdogPy`"" `
    -WorkingDirectory $RepoDir

$LogonTrigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$LogonTrigger.Delay = "PT${DelaySeconds}S"

$KeepAliveTrigger = New-ScheduledTaskTrigger `
    -Once `
    -At (Get-Date).AddMinutes(2) `
    -RepetitionInterval (New-TimeSpan -Minutes 10) `
    -RepetitionDuration (New-TimeSpan -Days 3650)

$Settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -Hidden `
    -ExecutionTimeLimit (New-TimeSpan -Seconds 0) `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -MultipleInstances IgnoreNew

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $Action `
    -Trigger @($LogonTrigger, $KeepAliveTrigger) `
    -Settings $Settings `
    -Description "LeapFar silent single-window background watchdog (pythonw.exe + minimized CDP Chrome 127.0.0.1:9222)." `
    -Force | Out-Null

# Replace any old `.cmd` Startup launcher with a zero-window `.vbs` wrapper around pythonw.exe
$StartupDir = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\Startup"
if (Test-Path $StartupDir) {
    $OldCmd = Join-Path $StartupDir "LeapFar_ReactiveSniper.cmd"
    if (Test-Path $OldCmd) { Remove-Item $OldCmd -Force -ErrorAction SilentlyContinue }
    $StartupVbs = Join-Path $StartupDir "LeapFar_SilentBoot.vbs"
    $VbsBody = "Set sh = CreateObject(""WScript.Shell"")`r`nsh.CurrentDirectory = ""$RepoDir""`r`nsh.Run """"""$PythonW"""" """"$WatchdogPy"""""", 0, False`r`n"
    Set-Content -Path $StartupVbs -Value $VbsBody -Encoding ASCII
}

Write-Host "========================================================================" -ForegroundColor Green
Write-Host " LeapFar Silent Single-Window Auto-Start Installed Successfully" -ForegroundColor Green
Write-Host "========================================================================" -ForegroundColor Green
Write-Host "  Task Name       : $TaskName (windowless pythonw.exe)"
Write-Host "  Chrome Mode     : Single minimized window (127.0.0.1:9222)"
Write-Host "  Runtime Log     : $RepoDir\logs\daemon_runtime.log"
