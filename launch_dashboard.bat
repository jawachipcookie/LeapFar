@echo off
title LeapFar — Operations Dashboard & System Info (Port 8787)
cd /d "%~dp0"
echo ============================================================
echo   Opening LeapFar Local Dashboard (http://127.0.0.1:8787)
echo ============================================================
".\.venv\Scripts\python.exe" dashboard_server.py --open
