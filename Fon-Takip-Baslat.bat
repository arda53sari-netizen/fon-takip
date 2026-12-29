@echo off
chcp 65001 >nul
setlocal

cd /d "%~dp0"

set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" (
    echo [HATA] .venv bulunamadi: %PY%
    pause
    exit /b 1
)

echo Fon Takip baslatiliyor...
echo Yerel adres: http://127.0.0.1:5000
echo iPhone adresi: http://192.168.1.22:5000
echo Kapatmak icin bu pencereyi kapat veya Ctrl+C yap.
echo.

"%PY%" app.py

echo.
echo Sunucu kapandi.
pause
