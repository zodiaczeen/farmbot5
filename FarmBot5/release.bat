@echo off
setlocal
set "ROOT=%~dp0"
echo === [1/4] Building signed FarmBot5 Android APK ===
call "%ROOT%build_android.bat" || exit /b 1

echo === [2/4] Running full unit + release smoke test suite ===
pushd "%ROOT%"
py -3.11 -m unittest test_streaming.py -v
if errorlevel 1 (
    popd
    exit /b 1
)
popd

echo === [3/4] Syncing runtime files and APK to local FarmBot5 install and dist ===
powershell -NoProfile -Command "$src='%ROOT%'.TrimEnd('\'); $files=@('host.py','fast_capture.py','wgc_capture.py','stream_runtime.py','h264_streamer.py','native_nvenc_encoder.py','webrtc_media.py','audio_streamer.py','gamepad_bridge.py','gaming_room.py','game_catalog.py','vm_bridge.py','vm_governor.py','session_report.py','telemetry_journal.py','access_sessions.py','udp_p2p.py','remote_gpu_profile.py','benchmark_gaming.py','cloudflare_tunnel.py','FarmBot5.apk','FarmBot5.apk.json'); $web=@('app.js','index.html','stream_client.js','style.css'); $targets=@(\"$env:LOCALAPPDATA\FarmBot5\",\"$env:LOCALAPPDATA\FarmBot5\_internal\",\"$src\dist\FarmBot5\",\"$src\dist\FarmBot5\_internal\"); foreach($t in $targets){ if(Test-Path $t){ foreach($f in $files){ if(Test-Path (Join-Path $src $f)){ Copy-Item (Join-Path $src $f) (Join-Path $t $f) -Force } }; $bt=Join-Path $t 'bin'; if((Test-Path (Join-Path $src 'bin\farmbot7_nvenc.exe')) -and (Test-Path $bt)){ Copy-Item (Join-Path $src 'bin\farmbot7_nvenc.exe') (Join-Path $bt 'farmbot7_nvenc.exe') -Force }; $wt=Join-Path $t 'web'; if(Test-Path $wt){ foreach($wf in $web){ if(Test-Path (Join-Path $src \"web\$wf\")){ Copy-Item (Join-Path $src \"web\$wf\") (Join-Path $wt $wf) -Force } } }; $pc=Join-Path $t '__pycache__'; if(Test-Path $pc){ Remove-Item $pc -Recurse -Force -ErrorAction SilentlyContinue } } }; if(Test-Path \"$src\Output\"){ Copy-Item \"$src\FarmBot5.apk\" \"$src\Output\FarmBot5.apk\" -Force; Copy-Item \"$src\FarmBot5.apk.json\" \"$src\Output\FarmBot5.apk.json\" -Force }" || exit /b 1

echo === [4/4] Publishing signed APK to GitHub Release apk-latest CDN ===
call "%ROOT%publish_apk_release.bat" || exit /b 1

echo.
echo === RELEASE COMPLETE AND VERIFIED ===
exit /b 0
