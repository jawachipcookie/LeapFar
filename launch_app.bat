@echo off
title LeapFar - Desktop App Dashboard (127.0.0.1:8765)
cd /d "%~dp0"

set "APP_URL=http://127.0.0.1:8765"
set "CHROME_EXE=C:\Program Files\Google\Chrome\Application\chrome.exe"
if not exist "%CHROME_EXE%" set "CHROME_EXE=C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"

if exist "%CHROME_EXE%" (
    start "" "%CHROME_EXE%" --app=%APP_URL% --window-size=1180,780
) else (
    start "" "%APP_URL%"
)
