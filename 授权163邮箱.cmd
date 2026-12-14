@echo off
setlocal
set "APP=%LOCALAPPDATA%\CodexMail163"
if not exist "%APP%\authorize.py" (
    echo Please run install.ps1 first.
    pause
    exit /b 1
)
start "" "%APP%\venv\Scripts\pythonw.exe" -E -s -X utf8 "%APP%\authorize.py"
