@echo off
title LeapFar - Disable Reboot Auto-Start
echo Removing LeapFar Scheduled Tasks and Startup Folder launcher...
schtasks /delete /tn "LeapFar_ReactiveSniper_AutoStart" /f >nul 2>&1
schtasks /delete /tn "LeapFar_ReactiveSniper_KeepAlive" /f >nul 2>&1
del /f /q "%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\LeapFar_ReactiveSniper.cmd" >nul 2>&1
echo Done! Reboot auto-start has been removed.
pause
