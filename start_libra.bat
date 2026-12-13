@echo off
setlocal enabledelayedexpansion
title Project Libra Desktop Workstation

set "LIBRA_ROOT=%~dp0"
if "%LIBRA_ROOT:~-1%"=="\" set "LIBRA_ROOT=%LIBRA_ROOT:~0,-1%"
cd /d "%LIBRA_ROOT%"

set "PYTHON_EXE="
if exist "%LIBRA_ROOT%\venv\Scripts\pythonw.exe" (
    set "PYTHON_EXE=%LIBRA_ROOT%\venv\Scripts\pythonw.exe"
) else if exist "%LIBRA_ROOT%\venv\Scripts\python.exe" (
    set "PYTHON_EXE=%LIBRA_ROOT%\venv\Scripts\python.exe"
) else (
    for %%P in (pythonw.exe python.exe) do (
        if not defined PYTHON_EXE (
            where %%P >nul 2>nul && set "PYTHON_EXE=%%P"
        )
    )
)

if not defined PYTHON_EXE (
    echo [Error] Python runtime not found. Please install Python 3.10+ or create .\venv.
    pause
    exit /b 1
)

echo Starting Project Libra Desktop Workstation...
start "" "%PYTHON_EXE%" "%LIBRA_ROOT%\ui\gui.py" %*

echo.
echo ======================================================
echo   Project Libra Desktop Workstation Online
echo   - Primary UI: Main PC Desktop App (including Ubuntu Live)
echo   - Friend Web Companion: http://127.0.0.1:8765
echo ======================================================
ping 127.0.0.1 -n 2 >nul
endlocal
