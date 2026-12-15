@echo off
setlocal EnableExtensions DisableDelayedExpansion
chcp 65001 >nul

if not defined BOT_DIR set "BOT_DIR=%~dp0."
cd /d "%BOT_DIR%" || goto :project_error
if not exist "requirements.txt" goto :project_error

set "PYTHON_EXE=.venv312\Scripts\python.exe"
if exist "%PYTHON_EXE%" goto :install

echo [*] Tao moi truong Python 3.12...
py -3.12 -c "import sys; sys.exit(sys.version_info[:2] != (3, 12))" >nul 2>&1
if not errorlevel 1 (
    py -3.12 -m venv .venv312 || goto :venv_error
    goto :install
)
python -c "import sys; sys.exit(sys.version_info[:2] != (3, 12))" >nul 2>&1 || goto :python_error
python -m venv .venv312 || goto :venv_error

:install
"%PYTHON_EXE%" -c "import sys; sys.exit(sys.version_info[:2] != (3, 12))" >nul 2>&1 || goto :venv_error

rem Old setups may have installed both OpenCV packages into the same cv2 directory.
"%PYTHON_EXE%" -m pip show opencv-python >nul 2>&1
if not errorlevel 1 (
    echo [*] Thay OpenCV ban GUI bang ban headless trong .venv312...
    "%PYTHON_EXE%" -m pip uninstall -y opencv-python opencv-python-headless || goto :install_error
)

echo [*] Cai thu vien tu requirements.txt...
"%PYTHON_EXE%" -m pip install -r requirements.txt || goto :install_error
"%PYTHON_EXE%" -m pip check || goto :install_error
"%PYTHON_EXE%" -B -c "import cv2, onnxruntime, telethon; from rapidocr import RapidOCR; from playwright.async_api import async_playwright" || goto :install_error

echo.
echo [OK] Da cai va kiem tra thu vien. Chay run.bat de khoi dong bot.
pause
exit /b 0

:project_error
echo [LOI] Khong tim thay requirements.txt trong "%BOT_DIR%".
goto :fail

:python_error
echo [LOI] Khong tim thay Python 3.12 qua py -3.12 hoac python trong PATH.
goto :fail

:venv_error
echo [LOI] Khong the su dung .venv312 voi Python 3.12. Kiem tra moi truong nay.
goto :fail

:install_error
echo [LOI] Cai dat hoac kiem tra thu vien that bai. Xem loi phia tren.

:fail
pause
exit /b 1
