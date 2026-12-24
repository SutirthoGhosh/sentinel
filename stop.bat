@echo off
setlocal EnableExtensions
cd /d "%~dp0"
title Sentinel - Stop

rem Gracefully stop the backend (finalizes any active recording) using the local control endpoint.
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
  echo [!] Python was not found, so the control script cannot run.
  echo     Close the Sentinel console window instead, or end python.exe in Task Manager.
  echo.
  pause
  exit /b 1
)

%PY_CMD% "%~dp0stop.py"
set "RC=%ERRORLEVEL%"
echo.
if not "%RC%"=="0" (
  echo Stop failed with code %RC%.
  pause
) else (
  rem Keep the window readable for a moment when double-clicked.
  ping -n 3 127.0.0.1 >nul
)
exit /b %RC%
