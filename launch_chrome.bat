@echo off
title LeapFar - Launch Chrome with CDP (Port 9222)
echo ============================================================================
echo Launching Chrome with Remote Debugging enabled on Port 9222...
echo Profile directory: "%USERPROFILE%\ChromeSuperleapProfile"
echo.
echo Log into SuperLeap once in this Chrome window — your session will stay saved!
echo ============================================================================

start "" "C:\Program Files\Google\Chrome\Application\chrome.exe" --remote-debugging-port=9222 --user-data-dir="%USERPROFILE%\ChromeSuperleapProfile"

