@echo off
setlocal EnableExtensions
cd /d "%~dp0"
title Sentinel - Setup

rem First-run setup only: creates .venv, installs dependencies, creates .env, checks FFmpeg. Does not start the server.
set "PY_CMD="
if exist ".venv\Scripts\python.exe" set "PY_CMD=.venv\Scripts\python.exe"
if not defined PY_CMD (
  where py >nul 2>nul
  if not errorlevel 1 set "PY_CMD=py -3"
)
if not defined PY_CMD (
  where python >nul 2>nul
  if not errorlevel 1 set "PY_CMD=python"
)
if not defined PY_CMD (
  echo.
  echo [!] Python 3.10 or newer was not found on this PC.
  echo     Install it from https://www.python.org/downloads/ ^(tick "Add python.exe to PATH"^)
  echo     and then run setup.bat again.
  echo.
  pause
  exit /b 1
)

%PY_CMD% "%~dp0launcher.py" --setup-only %*
set "RC=%ERRORLEVEL%"
echo.
if not "%RC%"=="0" echo Setup failed with code %RC%.
pause
exit /b %RC%
