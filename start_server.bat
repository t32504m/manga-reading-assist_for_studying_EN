@chcp 65001 >nul
@echo off
setlocal EnableExtensions
set PYTHONUNBUFFERED=1
set PYTHONUTF8=1
call "%~dp0server\find_venv.bat"
if exist "%VENV_PY%" goto start_ok
echo [ERROR] Python virtual environment was not found: %VENV_PY%
echo         Please run setup.bat first.
pause
exit /b 1
:start_ok
cd /d "%~dp0server"
"%VENV_PY%" -m uvicorn main:app --host 127.0.0.1 --port 8000
pause
