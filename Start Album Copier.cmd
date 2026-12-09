@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\pythonw.exe" (
    echo Follow the Windows setup in README.md, then open this launcher again.
    pause
    exit /b 1
)
start "" ".venv\Scripts\pythonw.exe" -m album_copier
