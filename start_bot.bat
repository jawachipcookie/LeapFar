@echo off
setlocal
cd /d "%~dp0"
if not exist "%~dp0logs" mkdir "%~dp0logs"

if /I "%~1"=="--foreground" (
    .\.venv\Scripts\python.exe superleap_daemon.py >> "%~dp0logs\daemon_runtime.log" 2>&1
    exit /b %ERRORLEVEL%
)

set "PYW=%~dp0.venv\Scripts\pythonw.exe"
if not exist "%PYW%" set "PYW=%~dp0.venv\Scripts\python.exe"
start "" /min "%PYW%" "%~dp0autostart_watchdog.py"
endlocal
