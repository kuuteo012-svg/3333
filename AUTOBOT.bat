@echo off
setlocal
chcp 65001 >nul
title AUTOBOT v4.7.6 FIX5 MM88 - Cong cu kiem tra
set "BOT_DIR=%~dp0"
if "%BOT_DIR:~-1%"=="\" set "BOT_DIR=%BOT_DIR:~0,-1%"

echo ============================================
echo   AUTOBOT v4.7.6 FIX5 MM88 - Kiem tra nhanh
echo ============================================
echo   Thu muc: %BOT_DIR%
echo   1 = Chay self_check.py (kiem tra file & cu phap)
echo   2 = Xem so lieu log gan nhat (CHUA_TOKEN / TIMEOUT / METRIC)
echo ============================================
echo.
set /p CHON=Go so 1 hoac 2 roi nhan Enter: 
powershell -NoProfile -ExecutionPolicy Bypass -Command "$s=[IO.File]::ReadAllText('%~f0'); $i=$s.IndexOf('#PS_'+'START'); Invoke-Expression $s.Substring($i)"
echo.
pause
exit /b

#PS_START
$ErrorActionPreference = 'Stop'
$chon = $env:CHON
$root = $env:BOT_DIR
$log  = Join-Path $root 'logs\bot_activity.log'
$py   = Join-Path $root '.venv312\Scripts\python.exe'
if (-not (Test-Path $py)) { $py = Join-Path $root 'venv\Scripts\python.exe' }

function Dem($p) {
  if (Test-Path $log) { (Select-String -Path $log -Pattern $p -Encoding UTF8 | Measure-Object).Count } else { 0 }
}

try {
  Set-Location $root

  if ($chon -eq '1') {
    if (-not (Test-Path $py)) { throw 'Khong thay .venv312. Hay chay setup.bat truoc.' }
    & $py -u (Join-Path $root 'self_check.py')
    if ($LASTEXITCODE -ne 0) { throw "self_check.py tra ma loi $LASTEXITCODE" }
  }
  elseif ($chon -eq '2') {
    Write-Host ("CHUA_TOKEN={0}  TIMEOUT={1}  CAPTCHA_INVALID={2}" -f (Dem 'Ch\S+ c\S+ token Turnstile'), (Dem 'TimeoutError'), (Dem 'CAPTCHA_INVALID')) -ForegroundColor Cyan
    Write-Host ''
    Write-Host '--- 30 dong METRIC submit gan nhat ---'
    if (Test-Path $log) {
      Select-String -Path $log -Pattern 'METRIC\] submit' -Encoding UTF8 | Select-Object -Last 30 | ForEach-Object { $_.Line }
    } else {
      Write-Host ("Khong thay file log: $log") -ForegroundColor Yellow
    }
  }
  else {
    throw 'Chi ho tro lua chon 1 hoac 2.'
  }
}
catch {
  Write-Host ''
  Write-Host ("LOI: " + $_.Exception.Message) -ForegroundColor Red
}
