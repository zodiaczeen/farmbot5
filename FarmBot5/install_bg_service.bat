@echo off
setlocal
set "HERE=%~dp0"
set "HERE=%HERE:~0,-1%"
set "ROOT=%HERE%\..\astra"
set "PORT=8765"
if not "%~1"=="" set "PORT=%~1"
if not "%~2"=="" (
    set "ROOT=%~2"
) else (
    for /f "usebackq delims=" %%R in (`powershell -NoProfile -Command "$p = Join-Path $env:LOCALAPPDATA 'FarmBot5\launcher.json'; if (Test-Path $p) { try { $j = Get-Content $p -Raw | ConvertFrom-Json; if ($j.engine_root -and (Test-Path $j.engine_root)) { Write-Output $j.engine_root } } catch {} }"`) do (
        if not "%%R"=="" set "ROOT=%%R"
    )
)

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
echo Using engine root: %ROOT%
reg add "HKCU\Software\Microsoft\Windows\CurrentVersion\Run" /v "FarmBot6Host" /t REG_SZ /d "\"%PYW%\" \"%HERE%\host_service.py\" --root \"%ROOT%\" --port %PORT%" /f >nul || exit /b 1

echo Starting FarmBot6Host silently in background on port %PORT%...
start "" "%PYW%" "%HERE%\host_service.py" --root "%ROOT%" --port %PORT%

powershell -NoProfile -Command ^
  "$ok = $false; for ($i=0; $i -lt 20; $i++) { Start-Sleep -Milliseconds 500; try { $r = Invoke-WebRequest -Uri 'http://127.0.0.1:%PORT%/api/health' -TimeoutSec 1 -UseBasicParsing; if ($r.StatusCode -eq 200) { $j = $r.Content | ConvertFrom-Json; if ($j.ok -eq $true -and ($j.host_id -or $j.version)) { $ok = $true; break } } } catch {} };" ^
  "if ($ok) { Write-Host 'SUCCESS! FarmBot6Host is LIVE at http://127.0.0.1:%PORT% (auto-starts on Windows login, no desktop EXE needed!)' } else { Write-Host 'WARNING: FarmBot6Host did not verify on port %PORT% yet - make sure no other service holds the port, then check farmbot5_host.log' }"
endlocal
