@echo off
setlocal
set "ROOT=%~dp0..\astra"
echo Stopping and removing FarmBot6Host background service...
echo stop>"%ROOT%\farmbot_service_stop"
powershell -NoProfile -Command "Stop-ScheduledTask -TaskName 'FarmBot6Host' -ErrorAction SilentlyContinue; Unregister-ScheduledTask -TaskName 'FarmBot6Host' -Confirm:$false -ErrorAction SilentlyContinue"
timeout /t 2 /nobreak >nul
del /q "%ROOT%\farmbot_service_stop" 2>nul
echo FarmBot6Host background service removed.
endlocal
