@echo off
setlocal enabledelayedexpansion

set "SDK=%LOCALAPPDATA%\Android\Sdk"
if not defined JAVA_HOME (
    if exist "%USERPROFILE%\.jdks\openjdk-22.0.1\bin\javac.exe" (
        set "JAVA_HOME=%USERPROFILE%\.jdks\openjdk-22.0.1"
    ) else if exist "C:\Program Files\Android\Android Studio\jbr\bin\javac.exe" (
        set "JAVA_HOME=C:\Program Files\Android\Android Studio\jbr"
    )
)
if defined JAVA_HOME (
    set "JDK=%JAVA_HOME%\bin"
    set "PATH=!JDK!;%PATH%"
) else (
    for /f "delims=" %%I in ('where javac 2^>nul') do (
        set "JDK=%%~dpI"
        set "JDK=!JDK:~0,-1!"
        goto :found_jdk
    )
)
:found_jdk
set "BT=%SDK%\build-tools\35.0.0"
set "PLATFORM=%SDK%\platforms\android-35\android.jar"
set "ROOT=%~dp0android_native"
set "BUILD=%ROOT%\build"
set "KEYSTORE=%ROOT%\farmbot5.jks"
set "OUT_APK=%~dp0FarmBot5.apk"
set "OUT_META=%~dp0FarmBot5.apk.json"

if not exist "%JDK%\javac.exe" (
    echo ERROR: OpenJDK not found. Set JAVA_HOME to a JDK 11+ installation.
    exit /b 1
)
if not exist "%BT%\aapt2.exe" (
    echo ERROR: Android build-tools 35.0.0 not found at "%BT%"
    exit /b 1
)
if not exist "%PLATFORM%" (
    echo ERROR: Android platform android-35 not found at "%PLATFORM%"
    exit /b 1
)

if exist "%BUILD%" rmdir /s /q "%BUILD%"
mkdir "%BUILD%\compiled" "%BUILD%\gen" "%BUILD%\classes" "%BUILD%\dex"

echo [1/6] Copying launcher icon...
if not exist "%ROOT%\res\mipmap-xxhdpi" mkdir "%ROOT%\res\mipmap-xxhdpi"
copy /y "%~dp0assets\farmbot5.png" "%ROOT%\res\mipmap-xxhdpi\ic_launcher.png" >nul

echo [2/6] Compiling resources with aapt2...
"%BT%\aapt2.exe" compile --dir "%ROOT%\res" -o "%BUILD%\compiled\res.zip" || exit /b 1
"%BT%\aapt2.exe" link -I "%PLATFORM%" --manifest "%ROOT%\AndroidManifest.xml" --java "%BUILD%\gen" -o "%BUILD%\unsigned.apk" "%BUILD%\compiled\res.zip" || exit /b 1

echo [3/6] Compiling all Java sources...
set "SOURCES=%BUILD%\sources.txt"
del /q "%SOURCES%" 2>nul
set "RJAVA=%BUILD%\gen\com\personal\farmbot5\R.java"
echo "!RJAVA:\=/!">>"%SOURCES%"
for %%F in ("%ROOT%\src\com\personal\farmbot5\*.java") do (
    set "JFILE=%%~fF"
    echo "!JFILE:\=/!">>"%SOURCES%"
)
"%JDK%\javac.exe" --release 11 -classpath "%PLATFORM%" -d "%BUILD%\classes" @"%SOURCES%" || exit /b 1

echo [4/6] Converting bytecode to DEX with d8...
pushd "%BUILD%\classes"
"%JDK%\jar.exe" cf "%BUILD%\classes.jar" . || exit /b 1
popd
call "%BT%\d8.bat" --min-api 26 --lib "%PLATFORM%" --output "%BUILD%\dex" "%BUILD%\classes.jar" || exit /b 1

echo [5/6] Packaging classes.dex and zipaligning...
powershell -NoProfile -Command "Add-Type -AssemblyName System.IO.Compression.FileSystem; $zip=[System.IO.Compression.ZipFile]::Open('%BUILD%\unsigned.apk','Update'); $e=$zip.GetEntry('classes.dex'); if($e){$e.Delete()}; [System.IO.Compression.ZipFileExtensions]::CreateEntryFromFile($zip,'%BUILD%\dex\classes.dex','classes.dex',[System.IO.Compression.CompressionLevel]::Optimal) | Out-Null; $zip.Dispose()" || exit /b 1
"%BT%\zipalign.exe" -f -p 4 "%BUILD%\unsigned.apk" "%BUILD%\aligned.apk" || exit /b 1

echo [6/6] Signing release APK and generating verified metadata sidecar...
if not exist "%KEYSTORE%" (
    "%JDK%\keytool.exe" -genkeypair -v -keystore "%KEYSTORE%" -storepass farmbot5release -keypass farmbot5release -alias farmbot5 -keyalg RSA -keysize 2048 -validity 10000 -dname "CN=FarmBot5, OU=Personal, O=FarmBot, L=Local, S=Local, C=US" || exit /b 1
)
call "%BT%\apksigner.bat" sign --ks "%KEYSTORE%" --ks-key-alias farmbot5 --ks-pass pass:farmbot5release --key-pass pass:farmbot5release --out "%OUT_APK%" "%BUILD%\aligned.apk" || exit /b 1
call "%BT%\apksigner.bat" verify --verbose "%OUT_APK%" || exit /b 1

powershell -NoProfile -Command "$x=[xml](Get-Content '%ROOT%\AndroidManifest.xml' -Raw); $ns='http://schemas.android.com/apk/res/android'; $vc=[int]$x.manifest.GetAttribute('versionCode',$ns); $vn=$x.manifest.GetAttribute('versionName',$ns); $sha=(Get-FileHash '%OUT_APK%' -Algorithm SHA256).Hash.ToLower(); $json=(@{version_code=$vc;version_name=$vn;sha256=$sha}|ConvertTo-Json -Compress); Set-Content -Path '%OUT_META%' -Value $json -Encoding ASCII; New-Item -ItemType Directory -Force -Path '%~dp0Output'|Out-Null; Copy-Item '%OUT_APK%' '%~dp0Output\FarmBot5.apk' -Force; Copy-Item '%OUT_META%' '%~dp0Output\FarmBot5.apk.json' -Force; Write-Host ('Metadata: ' + $json)" || exit /b 1

echo.
echo SUCCESS! Signed Pixel 7a APK + metadata built at:
echo   %OUT_APK%
echo   %OUT_META%
endlocal
