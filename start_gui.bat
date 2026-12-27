@echo off
setlocal EnableExtensions
set "ERRORLEVEL="
title Baidu Batch Transfer GUI

cd /d "%~dp0"
if not "%errorlevel%"=="0" goto :cd_failed

if not exist "gui_app.py" goto :missing_files
if not exist "requirements.txt" goto :missing_files

echo [INFO] Checking Python environment...
set "PY_CMD="
py -3 -c "import sys" >nul 2>&1
if "%errorlevel%"=="0" (
    set "PY_CMD=py -3"
    goto :python_found
)
python -c "import sys" >nul 2>&1
if "%errorlevel%"=="0" (
    set "PY_CMD=python"
    goto :python_found
)
goto :no_python

:python_found
set "PY_VER=unknown"
for /f "tokens=2" %%V in ('%PY_CMD% -V 2^>^&1') do set "PY_VER=%%V"
echo [INFO] Found Python %PY_VER% (%PY_CMD%).

%PY_CMD% -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1
if not "%errorlevel%"=="0" goto :old_python

%PY_CMD% -c "import tkinter" >nul 2>&1
if not "%errorlevel%"=="0" goto :no_tkinter

%PY_CMD% -c "import requests, openpyxl, websocket" >nul 2>&1
if "%errorlevel%"=="0" goto :launch_gui

echo.
echo [INFO] Missing Python dependencies detected. Installing automatically...
echo [INFO] First run may take a minute. Trying Tsinghua PyPI mirror...
%PY_CMD% -m pip install --disable-pip-version-check -i https://pypi.tuna.tsinghua.edu.cn/simple -r "requirements.txt"
if "%errorlevel%"=="0" goto :verify_deps

echo.
echo [WARN] Mirror install failed. Falling back to official PyPI...
%PY_CMD% -m pip install --disable-pip-version-check -r "requirements.txt"
if not "%errorlevel%"=="0" goto :pip_failed

:verify_deps
%PY_CMD% -c "import requests, openpyxl, websocket" >nul 2>&1
if not "%errorlevel%"=="0" goto :pip_failed

:launch_gui
echo [INFO] Starting Baidu Batch Transfer GUI...
%PY_CMD% "gui_app.py"
set "APP_EXIT=%errorlevel%"
if "%APP_EXIT%"=="0" exit /b 0
echo.
echo [ERROR] Application exited unexpectedly (exit code: %APP_EXIT%).
echo.
pause
exit /b %APP_EXIT%

:cd_failed
echo.
echo [ERROR] Failed to switch to the script directory.
echo.
pause
exit /b 1

:missing_files
echo.
echo [ERROR] Required project files (gui_app.py / requirements.txt) were not found.
echo Please extract the entire ZIP archive to a folder first, then run start_gui.bat.
echo.
pause
exit /b 1

:no_python
echo.
echo [ERROR] Python 3.10+ was not found.
echo.
echo Please download and install Python 3.10 or newer from:
echo   https://www.python.org/downloads/
echo.
echo IMPORTANT: Check "Add python.exe to PATH" during installation.
echo After installation, double-click start_gui.bat again.
echo.
pause
exit /b 1

:old_python
echo.
echo [ERROR] Python 3.10 or newer is required (detected: %PY_VER%).
echo.
echo Please download and install a newer Python from:
echo   https://www.python.org/downloads/
echo.
echo IMPORTANT: Check "Add python.exe to PATH" during installation.
echo.
pause
exit /b 1

:no_tkinter
echo.
echo [ERROR] Python module "tkinter" is not available.
echo.
echo Please run the Python installer again (Modify / Reinstall) from:
echo   https://www.python.org/downloads/
echo.
echo IMPORTANT: Make sure "tcl/tk and IDLE" is checked during installation.
echo.
pause
exit /b 1

:pip_failed
echo.
echo [ERROR] Failed to install required Python packages.
echo.
echo Please check your network connection (or proxy/VPN settings),
echo then try running one of these commands manually in this folder:
echo.
echo   %PY_CMD% -m pip install -r requirements.txt
echo   %PY_CMD% -m pip install -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt
echo.
pause
exit /b 1
