@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "PY=%~dp0..\.venv\Scripts\python.exe"
if not exist "%PY%" (
    goto fallback
)
if not exist "%~dp0..\.venv\pyvenv.cfg" (
    goto fallback
)
goto run

:fallback
echo [run_bot] venv поврежден или не найден. Пересоздаем...
python -m venv "%~dp0..\.venv"
"%~dp0..\.venv\Scripts\python.exe" -m pip install --upgrade pip >nul 2>&1
"%~dp0..\.venv\Scripts\python.exe" -m pip install -r "%~dp0requirements.txt"
set "PY=%~dp0..\.venv\Scripts\python.exe"

:run
echo [run_bot] Запуск через: %PY%
"%PY%" bot.py
echo.
echo [run_bot] Бот остановлен, код выхода: %ERRORLEVEL%
pause
