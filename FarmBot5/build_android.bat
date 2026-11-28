@echo off
setlocal enabledelayedexpansion

set "SDK=%LOCALAPPDATA%\Android\Sdk"
set "JAVA_HOME=C:\Program Files\Android\Android Studio\jbr"
set "JDK=%JAVA_HOME%\bin"
set "PATH=%JDK%;%PATH%"
set "BT=%SDK%\build-tools\35.0.0"
set "PLATFORM=%SDK%\platforms\android-35\android.jar"
set "ROOT=%~dp0android_native"
set "BUILD=%ROOT%\build"
set "KEYSTORE=%ROOT%\farmbot5.jks"
set "OUT_APK=%~dp0FarmBot5.apk"

if not exist "%JDK%\javac.exe" (
    echo ERROR: OpenJDK not found at "%JDK%"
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

echo [3/6] Compiling Java sources...
"%JDK%\javac.exe" --release 11 -classpath "%PLATFORM%" -d "%BUILD%\classes" "%BUILD%\gen\com\personal\farmbot5\R.java" "%ROOT%\src\com\personal\farmbot5\MainActivity.java" || exit /b 1

echo [4/6] Converting bytecode to DEX with d8...
pushd "%BUILD%\classes"
"%JDK%\jar.exe" cf "%BUILD%\classes.jar" . || exit /b 1
popd
call "%BT%\d8.bat" --min-api 26 --lib "%PLATFORM%" --output "%BUILD%\dex" "%BUILD%\classes.jar" || exit /b 1

echo [5/6] Packaging classes.dex and zipaligning...
powershell -NoProfile -Command "Add-Type -AssemblyName System.IO.Compression.FileSystem; $zip=[System.IO.Compression.ZipFile]::Open('%BUILD%\unsigned.apk','Update'); $e=$zip.GetEntry('classes.dex'); if($e){$e.Delete()}; [System.IO.Compression.ZipFileExtensions]::CreateEntryFromFile($zip,'%BUILD%\dex\classes.dex','classes.dex',[System.IO.Compression.CompressionLevel]::Optimal) | Out-Null; $zip.Dispose()" || exit /b 1
"%BT%\zipalign.exe" -f -p 4 "%BUILD%\unsigned.apk" "%BUILD%\aligned.apk" || exit /b 1

echo [6/6] Signing release APK...
if not exist "%KEYSTORE%" (
    "%JDK%\keytool.exe" -genkeypair -v -keystore "%KEYSTORE%" -storepass farmbot5release -keypass farmbot5release -alias farmbot5 -keyalg RSA -keysize 2048 -validity 10000 -dname "CN=FarmBot5, OU=Personal, O=FarmBot, L=Local, S=Local, C=US" || exit /b 1
)
call "%BT%\apksigner.bat" sign --ks "%KEYSTORE%" --ks-key-alias farmbot5 --ks-pass pass:farmbot5release --key-pass pass:farmbot5release --out "%OUT_APK%" "%BUILD%\aligned.apk" || exit /b 1
call "%BT%\apksigner.bat" verify --verbose "%OUT_APK%" || exit /b 1

echo.
echo SUCCESS! Signed Pixel 7a APK built at:
echo   %OUT_APK%
endlocal
