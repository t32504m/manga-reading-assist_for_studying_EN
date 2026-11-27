@chcp 65001 >nul
@echo off
setlocal EnableExtensions
set PYTHONUTF8=1

set "ROOT_DIR=%~dp0"
if "%ROOT_DIR:~-1%"=="\" set "ROOT_DIR=%ROOT_DIR:~0,-1%"
set "VENV_DIR=%ROOT_DIR%\server\venv"
set "VENV_PY=%VENV_DIR%\Scripts\python.exe"
set "SETUP_PY=%ROOT_DIR%\server\setup_env.py"

echo ==================================================
echo   Manga Reading Assistant Setup (Windows)
echo ==================================================

set "IS_CHECK=0"
for %%A in (%*) do (
    if /I "%%~A"=="--check" set "IS_CHECK=1"
)

if "%IS_CHECK%"=="1" (
    if exist "%VENV_PY%" (
        "%VENV_PY%" "%SETUP_PY%" %*
        exit /b %ERRORLEVEL%
    )
)

set "BASE_PY="
if exist "%VENV_PY%" goto have_venv

for %%V in (-3.10 -3.11 -3.12) do (
    py %%V -c "import sys; sys.exit(0 if (3,10)<=sys.version_info[:2]<=(3,12) else 1)" >nul 2>&1
    if not errorlevel 1 (
        set "BASE_PY=py %%V"
        goto create_venv
    )
)

python -c "import sys; sys.exit(0 if (3,10)<=sys.version_info[:2]<=(3,12) else 1)" >nul 2>&1
if not errorlevel 1 (
    set "BASE_PY=python"
    goto create_venv
)

echo.
echo [ERROR] Python 3.10 - 3.12 was not found.
echo         Install Python 3.10/3.11/3.12 from https://www.python.org/downloads/ and re-run setup.bat.
if "%IS_CHECK%"=="0" if "%MRA_NO_PAUSE%"=="" pause
exit /b 1

:create_venv
echo [setup] Creating virtual environment (%VENV_DIR%) ...
%BASE_PY% -m venv "%VENV_DIR%"
if errorlevel 1 (
    echo [ERROR] Failed to create virtual environment.
    if "%IS_CHECK%"=="0" if "%MRA_NO_PAUSE%"=="" pause
    exit /b 1
)

:have_venv
echo [setup] Running setup_env.py ...
"%VENV_PY%" "%SETUP_PY%" %*
set "EXIT_CODE=%ERRORLEVEL%"
if not "%EXIT_CODE%"=="0" (
    echo.
    echo [ERROR] Setup failed with exit code %EXIT_CODE%.
    if "%IS_CHECK%"=="0" if "%MRA_NO_PAUSE%"=="" pause
    exit /b %EXIT_CODE%
)

if "%IS_CHECK%"=="0" if "%MRA_NO_PAUSE%"=="" pause
exit /b 0
