@echo off
setlocal EnableExtensions DisableDelayedExpansion
title Local AI Monitor
pushd "%~dp0" || exit /b 1
set "VENV=.venv\Scripts\python.exe"
if exist "%VENV%" goto deps
echo Preparando el entorno de Local AI Monitor...
python -I -c "import sys; sys.exit(sys.version_info < (3,10))" >nul 2>&1
if errorlevel 1 goto launcher
python -I -m venv .venv
if errorlevel 1 goto error
goto deps

:launcher
py -3 -I -c "import sys; sys.exit(sys.version_info < (3,10))" >nul 2>&1
if errorlevel 1 goto missing
py -3 -I -m venv .venv
if errorlevel 1 goto error

:deps
"%VENV%" -I -c "import requests, psutil, sys; sys.exit(sys.version_info < (3,10))" >nul 2>&1
if not errorlevel 1 goto run
"%VENV%" -I -m pip install --disable-pip-version-check -r requirements.txt
if errorlevel 1 goto error

:run
"%VENV%" -I -X utf8 -u monitor.py %*
if errorlevel 1 goto error
popd
exit /b 0

:missing
echo Instala Python 3.10 o posterior desde https://www.python.org/downloads/
:error
echo Revisa los mensajes anteriores y las instrucciones del README.md.
popd
pause
exit /b 1
