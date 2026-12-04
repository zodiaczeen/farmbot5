@echo off
setlocal
set "ROOT=%~dp0"
if not exist "%ROOT%FarmBot5.apk" (
    echo ERROR: FarmBot5.apk not found. Run build_android.bat first.
    exit /b 1
)
if not exist "%ROOT%FarmBot5.apk.json" (
    echo ERROR: FarmBot5.apk.json not found. Run build_android.bat first.
    exit /b 1
)
gh release view apk-latest --repo zodiaczeen/farmbot5 >nul 2>&1
if errorlevel 1 (
    gh release create apk-latest "%ROOT%FarmBot5.apk" "%ROOT%FarmBot5.apk.json" --repo zodiaczeen/farmbot5 --target v6-native --title "FarmBot 5 Latest Android APK" --notes "Standalone signed Android APK release for self-updating FarmBot 5 phones without requiring an online PC."
) else (
    gh release upload apk-latest "%ROOT%FarmBot5.apk" "%ROOT%FarmBot5.apk.json" --repo zodiaczeen/farmbot5 --clobber
)
exit /b %ERRORLEVEL%
