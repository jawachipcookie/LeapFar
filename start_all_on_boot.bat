@echo off
setlocal
cd /d "%~dp0"
if not exist "%~dp0logs" mkdir "%~dp0logs"

REM Strict Single-Window Policy: ONE minimized CDP Chrome window on 127.0.0.1:9222 (never port 9223)
set "CDP_PORT=9222"
set "PROFILE_DIR=%USERPROFILE%\ChromeSuperleapProfile"
set "CHROME_EXE=C:\Program Files\Google\Chrome\Application\chrome.exe"
if not exist "%CHROME_EXE%" set "CHROME_EXE=C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"

powershell -NoProfile -WindowStyle Hidden -Command "try { $c = New-Object Net.Sockets.TcpClient('127.0.0.1', %CDP_PORT%); $c.Close(); exit 0 } catch { exit 1 }" >nul 2>&1
if errorlevel 1 (
    if exist "%CHROME_EXE%" (
        start "" /min "%CHROME_EXE%" --start-minimized --remote-debugging-address=127.0.0.1 --remote-debugging-port=%CDP_PORT% --user-data-dir="%PROFILE_DIR%" --disable-background-timer-throttling --disable-backgrounding-occluded-windows --disable-renderer-backgrounding --disable-features=CalculateNativeWindowOcclusion,IntensiveWakeUpThrottling --no-first-run --no-default-browser-check https://app.superleap.com
    )
)

set "PYW=%~dp0.venv\Scripts\pythonw.exe"
if not exist "%PYW%" set "PYW=%~dp0.venv\Scripts\python.exe"
start "" /min "%PYW%" "%~dp0autostart_watchdog.py"
endlocal
