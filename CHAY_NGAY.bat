@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"
set "PYTHON_EXE=.venv312\Scripts\python.exe"
if not exist "%PYTHON_EXE%" set "PYTHON_EXE=venv\Scripts\python.exe"
if not exist "%PYTHON_EXE%" (
  echo [LOI] Chua co .venv312. Hay copy thu muc bot nay de len thu muc bot cu, giu nguyen .env, .venv312 va file .session.
  echo [LOI] Neu cai moi hoan toan: chay setup.bat truoc, sau do tao .env tu .env.example.
  pause
  exit /b 1
)
if not exist ".env" (
  echo [LOI] Thieu .env. Giu lai .env hien co cua ban, khong ghi de bang .env.example.
  pause
  exit /b 1
)
echo [1/12] Cap nhat .env an toan...
"%PYTHON_EXE%" cap_nhat_env_p0.py || goto :fail
echo [2/12] Test Telegram Updates P0...
"%PYTHON_EXE%" test_telegram_updates_p0_offline.py || goto :fail
echo [3/12] Test Telegram Push P0...
"%PYTHON_EXE%" test_telegram_push_p0_offline.py || goto :fail
echo [4/12] Test Message Flow P0...
"%PYTHON_EXE%" test_message_flow_p0_offline.py || goto :fail
echo [5/12] Test Spoiler Latency...
"%PYTHON_EXE%" test_spoiler_latency_offline.py || goto :fail
echo [6/12] Test Rx Age Diag...
"%PYTHON_EXE%" test_rx_age_diag_offline.py || goto :fail
echo [7/12] Test Hot12...
"%PYTHON_EXE%" test_hot12_offline.py || goto :fail
echo [8/12] Test URL Auto Learn...
"%PYTHON_EXE%" test_url_auto_learn_offline.py || goto :fail
echo [9/12] Test CSKH Tail9...
"%PYTHON_EXE%" test_cskh_tail9_offline.py || goto :fail
echo [10/12] Test Channel Recovery...
"%PYTHON_EXE%" test_channel_recovery_offline.py || goto :fail
echo [11/12] Test Channel Recovery Startup...
"%PYTHON_EXE%" test_channel_recovery_startup_offline.py || goto :fail
echo [12/12] Self check...
"%PYTHON_EXE%" self_check.py || goto :fail
echo.
echo [OK] Kiem tra xong. Dang khoi dong bot...
call run.bat
exit /b %ERRORLEVEL%
:fail
echo.
echo [LOI] Kiem tra that bai. Bot chua duoc khoi dong.
pause
exit /b 1
