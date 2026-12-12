@echo off
chcp 65001 >nul
cd /d "%~dp0"

if not exist ".venv\Scripts\uvicorn.exe" (
    echo Создаю виртуальное окружение и ставлю зависимости...
    python -m venv --system-site-packages .venv
    .\.venv\Scripts\python.exe -m pip install fastapi uvicorn python-multipart
)

echo.
echo ========================================================
echo   Пульс · Питание (Команда «Династия»)
echo   Приложение: http://localhost:8000
echo   API Docs:   http://localhost:8000/docs
echo   Остановить: Ctrl + C
echo ========================================================
echo.

start "" "http://localhost:8000"
.\.venv\Scripts\uvicorn.exe app.main:app --host 0.0.0.0 --port 8000
pause
