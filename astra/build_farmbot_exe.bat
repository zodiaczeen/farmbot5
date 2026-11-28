@echo off
setlocal
cd /d "%~dp0"
echo Building FarmBot.exe - this bundles the desktop UI, not the existing engine.
python -m pip install "pyinstaller>=6,<7" pillow
if errorlevel 1 goto fail
set "BUILD=%TEMP%\FarmBot3_build"
if not exist "%BUILD%" mkdir "%BUILD%"
python -m PyInstaller --noconfirm --clean --onefile --windowed --name FarmBot --distpath "%CD%" --workpath "%BUILD%\work" --specpath "%BUILD%" farmbot_gui.py
if errorlevel 1 goto fail
echo.
echo Built %CD%\FarmBot.exe
pause
exit /b 0
:fail
echo Build failed. Run with the same Windows Python environment used for astra_bot.py.
pause
exit /b 1
