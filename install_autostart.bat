@chcp 65001 >nul
@echo off
cd /d "%~dp0server"
venv\Scripts\python.exe install_native_host.py %*
pause
