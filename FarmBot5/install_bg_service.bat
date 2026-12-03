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

del /q "%ROOT%\farmbot_service_stop" 2>nul

echo Registering FarmBot6Host auto-start (no Admin required)...
reg add "HKCU\Software\Microsoft\Windows\CurrentVersion\Run" /v "FarmBot6Host" /t REG_SZ /d "\"%PYW%\" \"%HERE%\host_service.py\" --root \"%ROOT%\" --port %PORT%" /f >nul || exit /b 1

echo Starting FarmBot6Host silently in background on port %PORT%...
start "" "%PYW%" "%HERE%\host_service.py" --root "%ROOT%" --port %PORT%

powershell -NoProfile -Command ^
  "$ok = $false; for ($i=0; $i -lt 20; $i++) { Start-Sleep -Milliseconds 500; try { $r = Invoke-WebRequest -Uri 'http://127.0.0.1:%PORT%/api/health' -TimeoutSec 1 -UseBasicParsing; if ($r.StatusCode -eq 200) { $ok = $true; break } } catch {} };" ^
  "if ($ok) { Write-Host 'SUCCESS! FarmBot6Host is LIVE at http://127.0.0.1:%PORT% (auto-starts on Windows login, no desktop EXE needed!)' } else { Write-Host 'WARNING: Port %PORT% did not respond yet - make sure old FarmBot5.exe is closed, then check astra\farmbot5_host.log' }"
endlocal
