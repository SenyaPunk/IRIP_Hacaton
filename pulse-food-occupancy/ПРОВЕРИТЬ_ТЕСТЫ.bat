@echo off
chcp 65001 >nul
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo Сначала запустите ЗАПУСТИТЬ_СЕРВЕР.bat или создайте .venv
    pause
    exit /b 1
)

.\.venv\Scripts\python.exe -m pytest -v
echo.
pause
