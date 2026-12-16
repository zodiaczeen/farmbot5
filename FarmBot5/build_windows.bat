@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
  if exist "%LOCALAPPDATA%\Programs\Python\Python311\python.exe" (
    "%LOCALAPPDATA%\Programs\Python\Python311\python.exe" -m venv .venv || exit /b 1
  ) else (
    py -3.11 -m venv .venv || exit /b 1
  )
)

.venv\Scripts\python.exe -m pip install PySide6 pyinstaller || exit /b 1
.venv\Scripts\python.exe -m PyInstaller --noconfirm --clean FarmBot5.spec || exit /b 1

for %%F in (host.py host_service.py stream_runtime.py access_sessions.py audio_streamer.py gamepad_bridge.py gaming_room.py game_catalog.py vm_bridge.py vm_governor.py resource_network_agent.py session_report.py report_book.py telemetry_journal.py udp_p2p.py remote_gpu_profile.py benchmark_gaming.py cloudflare_tunnel.py cloudflare_turn.py mini_qr.py fast_capture.py wgc_capture.py fast_touch.py h264_streamer.py native_nvenc_encoder.py webrtc_media.py webrtc_source.py install_bg_service.bat uninstall_bg_service.bat FarmBot5.apk FarmBot5.apk.json) do (
  if not exist "%%F" (echo Missing runtime file %%F & exit /b 1)
  copy /y "%%F" "dist\FarmBot5\%%F" >nul || exit /b 1
)
xcopy /e /i /y web dist\FarmBot5\web >nul || exit /b 1
for %%F in (go2rtc.exe ffmpeg.exe cloudflared.exe farmbot7_nvenc.exe) do (
  if exist "bin\%%F" (
    if not exist "dist\FarmBot5\bin" (
      mkdir "dist\FarmBot5\bin" || exit /b 1
    )
    copy /y "bin\%%F" "dist\FarmBot5\bin\%%F" >nul || exit /b 1
  )
)

echo Build output: dist\FarmBot5\FarmBot5.exe

set "ISCC="
if exist "C:\Program Files\Inno Setup 7\ISCC.exe" set "ISCC=C:\Program Files\Inno Setup 7\ISCC.exe"
if not defined ISCC if exist "C:\Program Files (x86)\Inno Setup 6\ISCC.exe" set "ISCC=C:\Program Files (x86)\Inno Setup 6\ISCC.exe"
if defined ISCC (
  echo Compiling Windows installer with Inno Setup...
  "%ISCC%" FarmBot5.iss || exit /b 1
  echo Installer output: Output\FarmBot5-Setup.exe
) else (
  echo Inno Setup not found; skipped installer build.
)
