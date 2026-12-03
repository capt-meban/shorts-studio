@echo off
cd /d "%~dp0"
if not exist "venv\Scripts\pythonw.exe" (
  echo Could not find venv\Scripts\pythonw.exe
  echo Put this file in the same folder as shorts_app.py and the venv folder.
  pause
  exit /b
)
start "" "venv\Scripts\pythonw.exe" shorts_app.py
