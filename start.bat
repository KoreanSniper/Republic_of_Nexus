@echo off
setlocal
chcp 65001 >nul
title Nexus
cd /d "%~dp0"

if not exist ".venv\Scripts\pythonw.exe" (
    echo [Nexus] Python 가상환경이 없습니다.
    echo py -3 -m venv .venv
    echo .venv\Scripts\python.exe -m pip install -r requirements.txt
    echo 위 명령으로 설치한 뒤 다시 실행해 주세요.
    pause
    exit /b 1
)

start "" "%~dp0.venv\Scripts\pythonw.exe" "%~dp0launcher.py"
exit /b 0
