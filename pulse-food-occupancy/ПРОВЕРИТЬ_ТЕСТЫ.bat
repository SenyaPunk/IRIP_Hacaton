@echo off
chcp 65001 >nul
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo Сначала запустите ЗАПУСТИТЬ_СЕРВЕР.bat или создайте .venv
    pause
    exit /b 1
)

set "result=0"
.\.venv\Scripts\python.exe -m pytest -v
if errorlevel 1 set "result=1"
where node >nul 2>nul
if errorlevel 1 (
    echo Для проверки интерфейса установите Node.js 22 или новее.
    set "result=1"
) else (
    node --test tests/test_camera_count.mjs tests/test_order_cart.mjs tests/test_food_access.mjs tests/test_food_labels.mjs
    if errorlevel 1 set "result=1"
)
echo.
if "%result%"=="0" (echo Все проверки пройдены.) else (echo Проверки завершились с ошибкой.)
pause
exit /b %result%
