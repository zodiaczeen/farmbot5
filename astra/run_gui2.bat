@echo off
cd /d "%~dp0"
python install_gui22.py
if errorlevel 1 (
  echo Engine patch rejected. Your engine file was not replaced. Check the message above.
  pause
  exit /b 1
)
python install_gui243.py
if errorlevel 1 (
  echo Adaptive storage patch rejected. Check the message above.
  pause
  exit /b 1
)
python install_gui244.py
if errorlevel 1 (
  echo Wall recovery patch rejected. Check message above.
  pause
  exit /b 1
)
python install_gui245.py
if errorlevel 1 (
  echo Batch glyph patch rejected. Check the message above.
  pause
  exit /b 1
)
python install_gui246.py
if errorlevel 1 (
  echo Single-wall fallback patch rejected. Check the message above.
  pause
  exit /b 1
)
python install_gui247.py
if errorlevel 1 (
  echo Capture policy patch rejected. Check the message above.
  pause
  exit /b 1
)
python install_gui248.py
if errorlevel 1 (
  echo Wall confirmation patch rejected. Check the message above.
  pause
  exit /b 1
)
python farmbot_gui.py
if errorlevel 1 pause
