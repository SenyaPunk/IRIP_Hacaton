@echo off
chcp 65001 >nul
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    python -m venv .venv || exit /b 1
)
.\.venv\Scripts\python.exe -c "import fastapi, uvicorn, multipart, numpy, PIL, onnxruntime" 2>nul
if errorlevel 1 (
    echo Устанавливаю зависимости для сервера и проверки камеры...
    .\.venv\Scripts\python.exe -m pip install -r requirements.txt || exit /b 1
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
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
pause
