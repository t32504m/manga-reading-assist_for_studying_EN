@echo off
set "MRA_SERVER_DIR=%~dp0"
if "%MRA_SERVER_DIR:~-1%"=="\" set "MRA_SERVER_DIR=%MRA_SERVER_DIR:~0,-1%"
set "VENV_DIR=%MRA_SERVER_DIR%\venv"
set "MRA_VENV_MARKER=%MRA_SERVER_DIR%\.venv_dir"
if not exist "%MRA_VENV_MARKER%" goto :mra_venv_done
set "MRA_CFG_VENV="
set /p MRA_CFG_VENV=<"%MRA_VENV_MARKER%"
if not defined MRA_CFG_VENV goto :mra_venv_done
if /I "%~1"=="--allow-missing" set "VENV_DIR=%MRA_CFG_VENV%" & goto :mra_venv_done
if exist "%MRA_CFG_VENV%\Scripts\python.exe" set "VENV_DIR=%MRA_CFG_VENV%" & goto :mra_venv_done
if not exist "%MRA_SERVER_DIR%\venv\Scripts\python.exe" set "VENV_DIR=%MRA_CFG_VENV%"
:mra_venv_done
set "VENV_PY=%VENV_DIR%\Scripts\python.exe"
