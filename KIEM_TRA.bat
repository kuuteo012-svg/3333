@echo off
setlocal
cd /d C:\Tool
.venv312\Scripts\python.exe "%~dp0diagnose_local.py" --root C:\Tool
pause
