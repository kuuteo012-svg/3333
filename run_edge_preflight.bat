@echo off
setlocal EnableExtensions DisableDelayedExpansion
chcp 65001 >nul
if not "%AUTOBOT_INTERNAL_PREFLIGHT%"=="1" exit /b 1

if not defined BOT_DIR set "BOT_DIR=%~dp0."
cd /d "%BOT_DIR%" || goto :project_error
set "BOT_DIR=%CD%"
if not exist "main_script.py" goto :project_error
if not exist ".env" goto :env_error

set "PYTHON_EXE=.venv312\Scripts\python.exe"
if not exist "%PYTHON_EXE%" set "PYTHON_EXE=venv\Scripts\python.exe"
if not exist "%PYTHON_EXE%" goto :venv_error

set "PYTHONIOENCODING=utf-8"
set "PYTHONUTF8=1"

rem Doc CDP_PORT va EDGE_PROFILE_DIR tu bien moi truong (bot_launcher truyen sang) hoac 1 lan goi Python duy nhat.
set "CDP_PORT=%AUTOBOT_CDP_PORT%"
set "EDGE_PROFILE_DIR=%AUTOBOT_EDGE_PROFILE_DIR%"
if not defined CDP_PORT (
    for /f "tokens=1,2 delims=|" %%A in ('%PYTHON_EXE% -B -c "from config import Config; p = Config.EDGE_CDP_PORT; ok = p in range(1, 65536) and Config.EDGE_CDP_HOST in ('127.0.0.1', 'localhost'); print(f'{p if ok else 0}|{Config.EDGE_PROFILE_DIR}')"') do (
        set "CDP_PORT=%%A"
        if not "%%B"=="" set "EDGE_PROFILE_DIR=%%B"
    )
)
if not defined CDP_PORT goto :config_error
if "%CDP_PORT%"=="0" goto :config_error
if not defined EDGE_PROFILE_DIR set "EDGE_PROFILE_DIR=%BOT_DIR%\edge_bot_profile"
if not exist "%EDGE_PROFILE_DIR%" mkdir "%EDGE_PROFILE_DIR%"

echo [*] Profile Edge cua bot: "%EDGE_PROFILE_DIR%"
set "CDP_WAIT_SECONDS=0"
title Browser Bot - Edge CDP %CDP_PORT%

if /I "%~1"=="--restart-edge" goto :force_restart_edge

echo [*] Kiem tra Edge CDP (HTTP + WebSocket) tai 127.0.0.1:%CDP_PORT%...
call :probe_edge
set "PROBE_RC=%ERRORLEVEL%"
if "%PROBE_RC%"=="0" goto :edge_ready
if "%PROBE_RC%"=="1" goto :launch_edge_clean
if "%PROBE_RC%"=="4" goto :edge_hung
if "%PROBE_RC%"=="2" goto :try_reclaim_port
goto :probe_error

:force_restart_edge
echo [*] Dang dong va khoi dong lai Edge theo yeu cau (--restart-edge)...
call :stop_stale_bot_edge
goto :launch_edge

:edge_hung
echo [!] Edge CDP tai 127.0.0.1:%CDP_PORT% dang bi treo (WebSocket khong phan hoi). Dang tu dong khoi dong lai Edge...
call :stop_stale_bot_edge
goto :launch_edge

:try_reclaim_port
echo [!] Cong %CDP_PORT% dang bi chiem nhung khong phan hoi CDP. Thu dong Edge cu cua profile bot...
call :stop_stale_bot_edge
call :probe_edge
set "PROBE_RC=%ERRORLEVEL%"
if "%PROBE_RC%"=="0" goto :edge_ready
if "%PROBE_RC%"=="1" goto :launch_edge
if "%PROBE_RC%"=="2" goto :port_in_use
if "%PROBE_RC%"=="4" goto :edge_fail
goto :probe_error

:launch_edge_clean
rem Probe found no CDP listener: close any Edge still using the bot profile without CDP.
call :stop_stale_bot_edge

:launch_edge
if not exist "%EDGE_EXE%" set "EDGE_EXE=%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"
if not exist "%EDGE_EXE%" set "EDGE_EXE=%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"
if not exist "%EDGE_EXE%" set "EDGE_EXE=%LocalAppData%\Microsoft\Edge\Application\msedge.exe"
if not exist "%EDGE_EXE%" goto :edge_exe_error

echo [*] Dang mo Microsoft Edge voi profile "%EDGE_PROFILE_DIR%"...
rem PATCH 2026-12-13: bot tu mo lai Edge sau khi Edge chet -> khoi phuc cac tab phien truoc (giu tab da dang nhap).
set "EDGE_EXTRA_FLAGS="
if "%AUTOBOT_RESTORE_SESSION%"=="1" set "EDGE_EXTRA_FLAGS=--restore-last-session"
rem START can keep the errorlevel from the first CDP probe when it succeeds.
ver >nul
start "Edge CDP %CDP_PORT%" "%EDGE_EXE%" %EDGE_EXTRA_FLAGS% --remote-debugging-port=%CDP_PORT% --remote-debugging-address=127.0.0.1 --remote-allow-origins=http://localhost:%CDP_PORT%,http://127.0.0.1:%CDP_PORT% --user-data-dir="%EDGE_PROFILE_DIR%" --profile-directory=Default --disable-background-networking --disable-sync --disable-translate --disable-component-update --disable-domain-reliability --disable-default-apps --no-first-run --no-default-browser-check --hide-crash-restore-bubble --mute-audio --disable-background-timer-throttling --disable-ipc-flooding-protection --disable-features=Translate,OptimizationHints,MediaRouter,DialMediaRouteProvider,AutofillServerCommunication,CalculateNativeWinOcclusion
if errorlevel 1 goto :edge_fail

set "CDP_WAIT_SECONDS=90"
echo [*] Cho Edge khoi tao profile va mo CDP, toi da %CDP_WAIT_SECONDS% giay...
call :probe_edge
set "PROBE_RC=%ERRORLEVEL%"
if "%PROBE_RC%"=="0" goto :edge_ready
if "%PROBE_RC%"=="2" goto :port_in_use
if "%PROBE_RC%"=="4" goto :edge_fail
if "%PROBE_RC%"=="1" goto :edge_fail
goto :probe_error

:edge_ready
if "%AUTOBOT_FAST_PREFLIGHT%"=="1" (
    echo [OK] Edge CDP da san sang tai 127.0.0.1:%CDP_PORT%.
    exit /b 0
)
echo [*] Kiem tra Playwright Attach thuc te...
"%PYTHON_EXE%" -B cdp_preflight.py %CDP_PORT%
if errorlevel 1 goto :attach_fail
echo [OK] Edge CDP va Playwright da san sang tai 127.0.0.1:%CDP_PORT%.
exit /b 0

:probe_edge
rem 0: Edge CDP ready (HTTP + WS Target.getTargets). 1: no listener. 2: occupied (non-Edge). 4: Edge CDP hung.
"%PYTHON_EXE%" -B bot_launcher.py --probe-cdp %CDP_PORT% --probe-wait %CDP_WAIT_SECONDS% >nul 2>&1
exit /b %ERRORLEVEL%

:stop_stale_bot_edge
rem Dong toan bo msedge.exe dung profile bot HOAC dang giu cong CDP (ke ca tien trinh con/nen bi treo).
powershell.exe -NoProfile -NonInteractive -Command ^
    "$dir = [IO.Path]::GetFullPath($env:EDGE_PROFILE_DIR).TrimEnd('\').ToLower(); $port = [int]$env:CDP_PORT;" ^
    "$pids = New-Object 'System.Collections.Generic.HashSet[int]';" ^
    "Get-CimInstance Win32_Process | Where-Object { $_.Name -eq 'msedge.exe' -and $_.CommandLine -and $_.CommandLine.ToLower().Replace('/', '\').Contains($dir) } | ForEach-Object { [void]$pids.Add([int]$_.ProcessId) };" ^
    "try { Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue | ForEach-Object { $p = Get-Process -Id $_.OwningProcess -ErrorAction SilentlyContinue; if ($p -and $p.ProcessName -eq 'msedge') { [void]$pids.Add([int]$p.Id) } } } catch {};" ^
    "foreach ($id in $pids) { Write-Output ('[*] Dong Edge cu cua bot, PID ' + $id); try { & taskkill.exe /PID $id /T /F | Out-Null } catch {} };" ^
    "if ($pids.Count -gt 0) { $sw = [Diagnostics.Stopwatch]::StartNew(); while ($sw.Elapsed.TotalSeconds -lt 8) { $c = New-Object System.Net.Sockets.TcpClient; try { $c.Connect('127.0.0.1', $port); $c.Dispose(); Start-Sleep -Milliseconds 300 } catch { $c.Dispose(); break } } }"
exit /b 0

:project_error
echo [LOI] Khong tim thay main_script.py trong "%BOT_DIR%".
goto :fail

:env_error
echo [LOI] Khong tim thay ".env". Hay tao tu .env.example va dien cau hinh.
goto :fail

:venv_error
echo [LOI] Khong tim thay moi truong Python. Hay chay setup.bat truoc.
goto :fail

:config_error
echo [LOI] Khong doc duoc cau hinh CDP. Kiem tra moi truong Python va EDGE_CDP_HOST/EDGE_CDP_PORT.
echo Chi ho tro EDGE_CDP_HOST=127.0.0.1 hoac localhost va cong tu 1 den 65535.
goto :fail

:port_in_use
echo [LOI] Cong %CDP_PORT% dang bi chiem va khong co endpoint CDP cua Microsoft Edge.
echo Hay giai phong cong hoac chon cong trong bang EDGE_CDP_PORT trong .env.
goto :fail

:probe_error
echo [LOI] Khong the chay buoc kiem tra CDP.
goto :fail

:edge_exe_error
echo [LOI] Khong tim thay msedge.exe. Hay cai Edge hoac dat bien EDGE_EXE.
goto :fail

:edge_fail
echo [LOI] Edge CDP tai 127.0.0.1:%CDP_PORT% chua san sang.
echo Kiem tra cong va profile "%EDGE_PROFILE_DIR%".
echo Neu van loi: mo Task Manager, dong het msedge.exe roi chay lai.
goto :fail

:attach_fail
echo [LOI] Playwright khong Attach duoc. Bot chua khoi dong.
echo Hay luu cong viec, dong Edge profile bot va thu run.bat --restart-edge.
goto :fail

:logs_error
echo [LOI] Khong the tao thu muc logs trong "%BOT_DIR%".

:fail
if /I "%~1"=="--edge-only" exit /b 1
if /I "%~2"=="--edge-only" exit /b 1
pause
exit /b 1
