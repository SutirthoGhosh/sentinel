@echo off
setlocal EnableExtensions
cd /d "%~dp0"
title Sentinel - Local Surveillance

rem Pick the interpreter: project venv first (fast path), then the Python launcher, then python on PATH.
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
  echo     and then run start.bat again.
  echo.
  pause
  exit /b 1
)

rem launcher.py creates .venv, installs requirements.txt, creates .env on first run, then starts run.py.
%PY_CMD% "%~dp0launcher.py" %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
  echo.
  echo Sentinel exited with code %RC%. Read the messages above for details.
  pause
)
exit /b %RC%
