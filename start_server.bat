@chcp 65001 >nul
@echo off
set PYTHONUNBUFFERED=1
set PYTHONUTF8=1
cd /d "%~dp0server"
venv\Scripts\python.exe -m uvicorn main:app --host 127.0.0.1 --port 8000
pause
