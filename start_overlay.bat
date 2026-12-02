@echo off
cd /d "%~dp0"
echo Installing / checking requirements...
py -m pip install -r requirements.txt
if errorlevel 1 (
    echo.
    echo Failed to install requirements. Check your Python installation and internet connection.
    pause
    exit /b 1
)
echo.
echo Starting Map Range Overlay 1.7.8...
py mortar_overlay.py
if errorlevel 1 pause
