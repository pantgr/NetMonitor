@echo off
REM Run from source (dev mode)
cd /d "%~dp0"
if not exist venv (
  echo Creating venv...
  python -m venv venv
  call venv\Scripts\activate.bat
  pip install -r requirements.txt
) else (
  call venv\Scripts\activate.bat
)
python app.py
pause
