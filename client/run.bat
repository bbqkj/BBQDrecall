@echo off
rem sortFile launcher: prefer the local .venv, hand off to the windowless VBS.
setlocal
cd /d "%~dp0"

set "VBS=%~dp0start_sortFile.vbs"
set "PYW=%~dp0.venv\Scripts\pythonw.exe"
set "PY=%~dp0.venv\Scripts\python.exe"

if not exist "%PY%" (
    echo [sortFile] Local virtual environment not found: %~dp0.venv
    echo.
    echo Create it first:
    echo   python -m venv .venv
    echo   .venv\Scripts\python.exe -m pip install -r requirements.txt
    echo.
    pause
    exit /b 1
)

if exist "%VBS%" (
    start "" wscript.exe //nologo "%VBS%"
    endlocal
    exit /b 0
)

start "" "%PYW%" "%~dp0main.py"
endlocal
exit /b 0
