@echo off
setlocal
set "EXPERIMENT="
cd /d "%~dp0"
set "TEMP=%CD%\.stage"
set "TMP=%TEMP%"
set "npm_config_cache=%TEMP%\npm"
set PYTHONDONTWRITEBYTECODE=1
set PYTHONUTF8=1
if not exist ".stage\venv\Scripts\python.exe" (echo Missing isolated virtual environment.& pause & exit /b 1)
".stage\venv\Scripts\python.exe" -c "import socket; s=socket.socket(); s.settimeout(0.3); raise SystemExit(1 if s.connect_ex(('127.0.0.1',8783))==0 else 0)"
if errorlevel 1 (echo Port 8783 is occupied; stop the matching preview first.& pause & exit /b 1)
if /i "%~1"=="wave-v2" (set MODE=preview& set "EXPERIMENT=--wave-v2-preview"& goto selected)
if /i "%~1"=="preview" (set MODE=preview& goto selected)
if /i "%~1"=="local" (set MODE=local& goto selected)
echo 1. Demonstration preview (synthetic catalogue)
echo 2. Local music library (explicitly selected files only)
echo 3. Experimental Wave V2 (synthetic tester, local only)
choice /c 123 /n /m "Choose environment [1/2/3]: "
if errorlevel 4 exit /b 1
if errorlevel 3 (set MODE=preview& set "EXPERIMENT=--wave-v2-preview"& goto selected)
if not errorlevel 1 exit /b 1
if errorlevel 2 (set MODE=local) else (set MODE=preview)
:selected
call npm --prefix web run build
if errorlevel 1 (pause & exit /b 1)
".stage\venv\Scripts\python.exe" -m web_tests.preview %MODE% %EXPERIMENT%
if errorlevel 1 pause
