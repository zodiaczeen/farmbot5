@echo off
setlocal
set "ROOT=%~dp0..\astra"
echo Stopping and removing FarmBot6Host background service...
echo stop>"%ROOT%\farmbot_service_stop"
reg delete "HKCU\Software\Microsoft\Windows\CurrentVersion\Run" /v "FarmBot6Host" /f >nul 2>&1
timeout /t 2 /nobreak >nul
del /q "%ROOT%\farmbot_service_stop" 2>nul
echo FarmBot6Host background service stopped and removed from Windows startup.
endlocal
