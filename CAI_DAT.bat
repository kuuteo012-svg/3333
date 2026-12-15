@echo off
setlocal
set "ROOT=C:\Tool"
if not exist "%ROOT%\.venv312\Scripts\python.exe" (
  echo [LOI] Khong tim thay Python tai C:\Tool\.venv312.
  pause
  exit /b 1
)
"%ROOT%\.venv312\Scripts\python.exe" "%~dp0install_patch.py" "%ROOT%"
if errorlevel 1 echo [LOI] Chua cai duoc ban va. Gui ket qua CMD de kiem tra.
pause
