@chcp 65001 >nul
@echo off
setlocal EnableExtensions
set PYTHONUTF8=1
call "%~dp0server\find_venv.bat"
if exist "%VENV_PY%" goto venv_ok
echo [ERROR] Python virtual environment was not found: %VENV_PY%
echo         Please run setup.bat first.
if "%MRA_NO_PAUSE%"=="" pause
exit /b 1
:venv_ok
cd /d "%~dp0server"
"%VENV_PY%" install_native_host.py %*
set "MRA_EXIT=%ERRORLEVEL%"
if not "%MRA_EXIT%"=="0" (
    if "%MRA_NO_PAUSE%"=="" pause
    exit /b %MRA_EXIT%
)
set "MRA_MANIFEST=%~dp0server\com.manga_assistant.launcher.json"
if not exist "%MRA_MANIFEST%" goto reg_done
for %%K in (
    "HKCU\Software\Google\Chrome\NativeMessagingHosts\com.manga_assistant.launcher"
    "HKCU\Software\Microsoft\Edge\NativeMessagingHosts\com.manga_assistant.launcher"
    "HKCU\Software\BraveSoftware\Brave-Browser\NativeMessagingHosts\com.manga_assistant.launcher"
    "HKCU\Software\Vivaldi\NativeMessagingHosts\com.manga_assistant.launcher"
    "HKCU\Software\Chromium\NativeMessagingHosts\com.manga_assistant.launcher"
) do reg add %%K /ve /t REG_SZ /d "%MRA_MANIFEST%" /f >nul 2>&1
:reg_done
if "%MRA_NO_PAUSE%"=="" pause
