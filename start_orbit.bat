@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
if not exist ".venv\Scripts\pythonw.exe" (
    echo [ORBIT] 가상환경을 먼저 생성하세요.
    echo py -3 -m venv .venv
    echo .venv\Scripts\python.exe -m pip install -r requirements-orbit.txt
    pause
    exit /b 1
)
start "" "%~dp0.venv\Scripts\pythonw.exe" "%~dp0orbit_launcher.py"
exit /b 0
