@echo off
setlocal
cd /d "%~dp0"
chcp 65001 >nul
call :findpy || exit /b 1
echo Using: %PY%
%PY% --version
echo.
echo Installing the packages the demo needs (numpy, pandas, paho-mqtt)...
%PY% -m pip install --disable-pip-version-check -r demo\requirements.txt
if errorlevel 1 (
  echo.
  echo [X] pip install failed. Check the internet connection and try again.
  pause
  exit /b 1
)
echo.
%PY% -m demo --check
echo.
pause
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
