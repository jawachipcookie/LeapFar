@echo off
title LeapFar - Launch Minimized Single-Window SuperLeap Chrome (127.0.0.1:9222)
set "CHROME_EXE=C:\Program Files\Google\Chrome\Application\chrome.exe"
if not exist "%CHROME_EXE%" set "CHROME_EXE=C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"

if not exist "%CHROME_EXE%" (
    echo [ERROR] Could not find chrome.exe in C:\Program Files\Google\Chrome\Application\
    exit /b 1
)

powershell -NoProfile -WindowStyle Hidden -Command "try { $c = New-Object Net.Sockets.TcpClient('127.0.0.1', 9222); $c.Close(); exit 0 } catch { exit 1 }" >nul 2>&1
if errorlevel 1 (
    start "" /min "%CHROME_EXE%" --start-minimized --remote-debugging-address=127.0.0.1 --remote-debugging-port=9222 --user-data-dir="%USERPROFILE%\ChromeSuperleapProfile" --disable-background-timer-throttling --disable-backgrounding-occluded-windows --disable-renderer-backgrounding --disable-features=CalculateNativeWindowOcclusion,IntensiveWakeUpThrottling --no-first-run --no-default-browser-check https://app.superleap.com
)
