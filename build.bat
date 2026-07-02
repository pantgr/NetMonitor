@echo off
REM Build single-file Windows .exe with PyInstaller
cd /d "%~dp0"

if not exist venv (
  echo Creating venv...
  python -m venv venv
)
call venv\Scripts\activate.bat

pip install -r requirements.txt
pip install pyinstaller

pyinstaller --noconfirm --onefile --noconsole ^
  --name NetMonitor ^
  --add-data "templates;templates" ^
  --add-data "static;static" ^
  --add-data "hosts.example.json;." ^
  --add-data "macros.example.json;." ^
  --icon "static\favicon.ico" ^
  app.py

echo.
echo ====================================
echo  Built: dist\NetMonitor.exe
echo  Place hosts.json next to the .exe to customize.
echo ====================================
pause
