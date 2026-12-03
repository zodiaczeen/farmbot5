@echo off
setlocal
set "HERE=%~dp0"
set "HERE=%HERE:~0,-1%"
set "ROOT=%HERE%\..\astra"
set "PORT=8765"
if not "%~1"=="" set "PORT=%~1"

set "PYW=%LOCALAPPDATA%\Programs\Python\Python38\pythonw.exe"
if not exist "%PYW%" set "PYW=%LOCALAPPDATA%\Programs\Python\Python38\python.exe"
if not exist "%PYW%" (
    for /f "delims=" %%I in ('where pythonw 2^>nul') do set "PYW=%%I"
)
if not exist "%PYW%" (
    echo ERROR: Python 3.8 pythonw.exe not found!
    exit /b 1
)

echo Registering FarmBot6Host Windows Logon Task (no desktop EXE required)...
powershell -NoProfile -Command ^
  "$action = New-ScheduledTaskAction -Execute '%PYW%' -Argument '\"%HERE%\host_service.py\" --root \"%ROOT%\" --port %PORT%' -WorkingDirectory '%HERE%';" ^
  "$trigger = New-ScheduledTaskTrigger -AtLogOn;" ^
  "$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1);" ^
  "Register-ScheduledTask -TaskName 'FarmBot6Host' -Action $action -Trigger $trigger -Settings $settings -Description 'FarmBot 6 Always-On Background Host (independent of desktop EXE)' -Force | Out-Null;" ^
  "Start-ScheduledTask -TaskName 'FarmBot6Host';" || exit /b 1

echo.
echo SUCCESS! FarmBot6Host background service is registered and running on port %PORT%.
echo Your Android app now works 24/7 even when FarmBot5.exe is completely closed.
endlocal
