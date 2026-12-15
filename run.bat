@echo off
setlocal EnableExtensions DisableDelayedExpansion
chcp 65001 >nul
if not defined BOT_DIR set "BOT_DIR=%~dp0."
cd /d "%BOT_DIR%" || goto :fail
set "BOT_DIR=%CD%"
if not exist "main_script.py" goto :fail
if not exist "bot_launcher.py" goto :fail
if not exist "run_edge_preflight.bat" goto :fail
if not exist ".env" goto :env_error
set "PYTHON_EXE=.venv312\Scripts\python.exe"
if not exist "%PYTHON_EXE%" set "PYTHON_EXE=venv\Scripts\python.exe"
if not exist "%PYTHON_EXE%" goto :venv_error
set "PYTHONIOENCODING=utf-8"
set "PYTHONUTF8=1"

rem ---- Tu khoi dong lai khi bot crash (ma thoat 1) ----
rem Khong restart khi: thoat binh thuong (0), da co bot chay (23), loi session (78),
rem nguoi dung tu tat bang Ctrl+C / dong cua so (0 hoac 130).
rem Chay on dinh >= 600s thi dem lai tu dau; qua BOT_MAX_AUTO_RESTARTS lan crash lien tiep thi dung.
if not defined BOT_MAX_AUTO_RESTARTS set "BOT_MAX_AUTO_RESTARTS=5"
if not defined BOT_RESTART_DELAY set "BOT_RESTART_DELAY=10"
set "BOT_RESTARTS=0"
set "BOT_ARGS=%*"

:run_bot
call :now BOT_T0
"%PYTHON_EXE%" -u bot_launcher.py %BOT_ARGS%
set "BOT_EXIT=%ERRORLEVEL%"
if "%BOT_EXIT%"=="23" (
    echo [INFO] Bot dang chay hoac khoa khong kha dung. Khong mo them bot.
    echo [INFO] Hay quay lai cua so bot dang chay. Nhan phim bat ky de dong cua so nay.
    pause >nul
    exit /b 23
)
if /I "%~1"=="--edge-only" exit /b %BOT_EXIT%
if /I "%~2"=="--edge-only" exit /b %BOT_EXIT%
if not "%BOT_EXIT%"=="1" goto :stopped
call :now BOT_T1
set /a BOT_UPTIME=BOT_T1-BOT_T0
if %BOT_UPTIME% LSS 0 set /a BOT_UPTIME+=86400
if %BOT_UPTIME% GEQ 600 set "BOT_RESTARTS=0"
set /a BOT_RESTARTS+=1
if %BOT_RESTARTS% GTR %BOT_MAX_AUTO_RESTARTS% goto :stopped
echo.
echo [CANH BAO] Bot dung bat thuong (ma 1) sau %BOT_UPTIME%s. Tu khoi dong lai lan %BOT_RESTARTS%/%BOT_MAX_AUTO_RESTARTS% sau %BOT_RESTART_DELAY%s. Nhan Ctrl+C de huy.
timeout /t %BOT_RESTART_DELAY% /nobreak >nul
rem Lan restart sau KHONG truyen lai tham so (tranh --restart-edge dong Edge dang dang nhap).
set "BOT_ARGS="
goto :run_bot

:stopped
echo.
echo Bot da dung - ma thoat: %BOT_EXIT%
if "%BOT_EXIT%"=="0" exit /b 0
if "%BOT_EXIT%"=="130" exit /b 0
pause
exit /b %BOT_EXIT%

:now
rem Tinh so giay trong ngay bang CMD thuan (0ms, khong goi PowerShell moi lan bat bot)
setlocal EnableDelayedExpansion
set "t=%TIME: =0%"
set /a "s=(1!t:~0,2!-100)*3600 + (1!t:~3,2!-100)*60 + (1!t:~6,2!-100)"
endlocal & set "%~1=%s%"
exit /b 0

:env_error
echo [LOI] Thieu .env. Giu lai .env hien co cua ban.
goto :fail
:venv_error
echo [LOI] Khong tim thay Python. Hay chay setup.bat truoc.
:fail
echo [LOI] Kiem tra thu muc va cac file FIX10.
pause
exit /b 1
