@echo off
setlocal
cd /d "%~dp0"
where py >nul 2>nul
if not errorlevel 1 (
  py -3 money_management_web.py
) else (
  python money_management_web.py
)
if errorlevel 1 (
  echo.
  echo Aplikasi tidak dapat dijalankan. Pastikan Python sudah terpasang.
  pause
)
