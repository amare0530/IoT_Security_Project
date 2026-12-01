@echo off
setlocal
cd /d "%~dp0"
chcp 65001 >nul
rem Open in Windows Terminal (maximized) when available: it draws the
rem three panes and Chinese text correctly. Already inside it or VS Code: stay.
if not defined WT_SESSION if /i not "%TERM_PROGRAM%"=="vscode" (
  where wt >nul 2>&1 && (
    start "" wt -w new --maximized -d "%~dp0." cmd /k ""%~f0" %*"
    exit /b 0
  )
)
call :findpy || exit /b 1
%PY% -m demo --auto %*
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
