@echo off
title Underpass Watch
cd /d "%~dp0"
where python >nul 2>nul || (echo Python was not found. Install it from https://www.python.org/downloads/ and tick "Add python.exe to PATH". & pause & exit /b 1)
if not exist .venv\Scripts\python.exe (echo Creating virtual environment... & python -m venv .venv)
echo Installing packages (first run takes a minute)...
.venv\Scripts\python.exe -m pip install -q -r requirements.txt
if errorlevel 1 (echo Package install failed. & pause & exit /b 1)
set RAIN_SOURCE=openmeteo
echo Starting Underpass Watch at http://127.0.0.1:8000  (close this window to stop it)
start "" cmd /c "timeout /t 5 >nul & start http://127.0.0.1:8000"
.venv\Scripts\python.exe -m uvicorn app.main:app --port 8000
pause
