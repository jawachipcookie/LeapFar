@echo off
title LeapFar - Pre-Flight Diagnostics & Tester
cd /d "%~dp0"
.\.venv\Scripts\python.exe setup_and_test.py
pause

