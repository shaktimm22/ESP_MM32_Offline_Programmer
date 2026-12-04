@echo off
rem Keil uVision entry point for keil_flash.py (Options for Target > Utilities > Use External Tool for Flash Programming).
rem   Command:   <this folder>\keil_flash.bat
rem   Arguments: --port COM5 "#H"
rem Picks a Python 3 and installs pyserial into it if needed. Never pauses: uVision waits for this to finish.
setlocal
set "VIRTUAL_ENV="
set "PY="

py -3 -c "import sys" >nul 2>&1 && set "PY=py -3"
if not defined PY if exist "C:\Python313\python.exe" set "PY=C:\Python313\python.exe"
if not defined PY python -c "import sys; sys.exit(sys.version_info < (3, 8))" >nul 2>&1 && set "PY=python"
if not defined PY (
  echo *** Error: no Python 3 found. Install it from python.org.
  exit /b 2
)

%PY% -c "import serial" >nul 2>&1 || %PY% -m pip install --quiet --disable-pip-version-check --no-warn-script-location pyserial >nul 2>&1
%PY% -u "%~dp0keil_flash.py" %*
exit /b %errorlevel%
