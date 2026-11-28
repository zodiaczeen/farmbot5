@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
  if exist "%LOCALAPPDATA%\Programs\Python\Python311\python.exe" (
    "%LOCALAPPDATA%\Programs\Python\Python311\python.exe" -m venv .venv || exit /b 1
  ) else (
    py -3.11 -m venv .venv || exit /b 1
  )
  .venv\Scripts\python.exe -m pip install --upgrade pip || exit /b 1
  .venv\Scripts\python.exe -m pip install PySide6 pyinstaller || exit /b 1
)

.venv\Scripts\python.exe desktop.py %*
