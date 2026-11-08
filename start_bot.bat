@echo off
title LeapFar - Unified SuperLeap Daemon
cd /d "%~dp0"
.\.venv\Scripts\python.exe superleap_daemon.py
pause
