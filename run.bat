@echo off
REM GT Windows laptop: Command Prompt only (PowerShell scripts are disabled).
REM Never activates the venv; calls .venv\Scripts\python.exe directly.
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
  echo Creating virtual environment...
  py -3 -m venv .venv || python -m venv .venv
  if errorlevel 1 ( echo Could not create venv. Is Python 3.11+ installed? & exit /b 1 )
)

REM pip honours HTTPS_PROXY / PIP_CERT from the environment or local\.env-derived settings.
".venv\Scripts\python.exe" -m pip install -q -r requirements.txt
if exist "requirements-windows.txt" ".venv\Scripts\python.exe" -m pip install -q -r requirements-windows.txt

".venv\Scripts\python.exe" -m ppa serve %*
endlocal
