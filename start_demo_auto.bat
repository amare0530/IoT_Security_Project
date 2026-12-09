@echo off
setlocal
cd /d "%~dp0"
call :findpy || exit /b 1
%PY% -c "import numpy, pandas, paho.mqtt.client" >nul 2>&1
if errorlevel 1 (
  echo.
  echo [X] Packages are missing. Double-click setup_demo.bat first.
  echo.
  pause
  exit /b 1
)
rem The demo runs in a small minimized window and opens the browser by itself.
rem Closing that window (or pressing the end button on the page) stops the demo.
start "SRAM-PUF demo - close this window to stop" /min cmd /c "chcp 65001 >nul & %PY% -m demo --auto %* || pause"
exit /b 0

:findpy
set "PY="
py -3.11 -c "import sys" >nul 2>&1 && set "PY=py -3.11"
if not defined PY py -3 -c "import sys" >nul 2>&1 && set "PY=py -3"
if not defined PY python -c "import sys" >nul 2>&1 && set "PY=python"
if not defined PY (
  echo.
  echo [X] Python not found. Install Python 3.11 from https://www.python.org/downloads/
  echo     and tick "Add python.exe to PATH" during setup, then run this file again.
  echo.
  pause
  exit /b 1
)
exit /b 0
