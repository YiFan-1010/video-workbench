@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo Starting video workbench...
echo.
set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" (
    echo [ERROR] Virtual environment not found: %PY%
    echo Please recreate it with: python -m venv --system-site-packages .venv
    pause
    exit /b 1
)
start "" /b cmd /c "ping -n 3 127.0.0.1 >nul & start "" http://127.0.0.1:8765"
echo Service URL: http://127.0.0.1:8765
echo Press Ctrl+C in this window to stop the server.
echo.
"%PY%" server.py
pause
