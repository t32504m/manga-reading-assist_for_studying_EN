@echo off
setlocal EnableExtensions
@chcp 65001 >nul 2>&1
call "%~dp0find_venv.bat"
"%VENV_PY%" -u "%~dp0native_host.py"
