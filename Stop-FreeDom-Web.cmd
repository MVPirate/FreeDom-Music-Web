@echo off
setlocal
cd /d "%~dp0"
set PYTHONDONTWRITEBYTECODE=1
set PYTHONUTF8=1
if not exist ".stage\venv\Scripts\python.exe" (echo Missing isolated virtual environment.& exit /b 1)
".stage\venv\Scripts\python.exe" -m web_tests.preview stop
