@echo off
chcp 65001 >nul
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    py -3.12 -V >nul 2>nul
    if errorlevel 1 (
        python -m venv .venv || exit /b 1
    ) else (
        py -3.12 -m venv .venv || exit /b 1
    )
)
.\.venv\Scripts\python.exe -c "import fastapi, uvicorn, multipart, numpy, PIL, onnxruntime, cv2, pgserver, psycopg, sqlalchemy, alembic, pydantic_settings, jwt, cryptography, tzdata, pywebpush, py_vapid; raise SystemExit(not ((4,10) <= tuple(map(int, cv2.__version__.split('.')[:2])) < (5,0)))" 2>nul
if errorlevel 1 (
    echo Устанавливаю зависимости для сервера, предзаказа и проверки камеры...
    .\.venv\Scripts\python.exe -m pip install -r requirements.txt || exit /b 1
)

echo.
echo ========================================================
echo   Пульс / Питание (Команда «Династия»)
echo   Приложение: http://127.0.0.1:8000
echo   API Docs:   http://127.0.0.1:8000/docs
echo   Остановить: Ctrl + C
echo ========================================================
echo.

start "" "http://127.0.0.1:8000"
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
pause
