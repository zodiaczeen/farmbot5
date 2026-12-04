@echo off
title FarmBot 6 - Enable 1Gbps Direct Wi-Fi (LAN)
net session >nul 2>&1
if %errorlevel% neq 0 (
    powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
    exit /b
)
echo Adding Windows Firewall rule for FarmBot 6 Direct LAN (TCP 8765)...
netsh advfirewall firewall delete rule name="FarmBot 6 Direct LAN (TCP 8765)" >nul 2>&1
netsh advfirewall firewall add rule name="FarmBot 6 Direct LAN (TCP 8765)" dir=in action=allow protocol=TCP localport=8765 profile=any
if %errorlevel% equ 0 (
    echo.
    echo SUCCESS! Direct 1Gbps Wi-Fi LAN streaming on port 8765 is now UNLOCKED.
    echo Your phone will now connect directly as "LAN - NVENC - 60 FPS" with under 2ms ping!
) else (
    echo FAILED to add firewall rule.
)
echo.
pause
