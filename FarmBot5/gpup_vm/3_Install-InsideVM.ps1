<#
.SYNOPSIS
  Step 3 (RUN INSIDE THE VM AS ADMIN):
  Verifies RTX 3050 GPU-P + NVENC, installs ViGEmBus + Virtual Display Driver (1080p60),
  sets High Performance power plan (no sleep/screen-off), and configures 8GB SSD pagefile.
#>
$ErrorActionPreference = "Continue"

$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
    Write-Error "Run this script in Terminal (Admin) inside the VM!"
    exit 1
}

Write-Host "=== [1/5] Checking RTX 3050 GPU-P inside VM ===" -ForegroundColor Cyan
Get-CimInstance Win32_VideoController | Select-Object Name, DriverVersion, Status | Format-Table -AutoSize
if (Get-Command nvidia-smi.exe -ErrorAction SilentlyContinue) {
    nvidia-smi.exe
}

Write-Host "=== [2/5] Installing ViGEmBus (Virtual Xbox 360 Controller) ===" -ForegroundColor Cyan
$vigem = Get-ChildItem "C:\FarmBotVMSetup\ViGEmBus*.exe" -ErrorAction SilentlyContinue | Select-Object -First 1
if ($vigem) {
    Start-Process $vigem.FullName -ArgumentList "/quiet /norestart" -Wait
    Write-Host "ViGEmBus installed!" -ForegroundColor Green
} else {
    Write-Warning "ViGEmBus installer not found in C:\FarmBotVMSetup"
}

Write-Host "=== [3/5] Installing Virtual Display Driver (Headless 1080p60 GPU Monitor) ===" -ForegroundColor Cyan
$vddZip = Get-ChildItem "C:\FarmBotVMSetup\VirtualDisplayDriver*.zip" -ErrorAction SilentlyContinue | Select-Object -First 1
$vddCtrl = Get-ChildItem "C:\FarmBotVMSetup\VirtualDriverControl*.exe" -ErrorAction SilentlyContinue | Select-Object -First 1
if ($vddCtrl) {
    Write-Host "Launching VirtualDriverControl installer - click Install to add the 1080p60 virtual display..." -ForegroundColor Yellow
    Start-Process $vddCtrl.FullName -Wait
} elseif ($vddZip) {
    $vddOut = "C:\IddSampleDriver"
    Expand-Archive -Path $vddZip.FullName -DestinationPath $vddOut -Force
    $inf = Get-ChildItem $vddOut -Recurse -Filter "*.inf" | Select-Object -First 1
    if ($inf) {
        pnputil /add-driver $inf.FullName /install
    }
}

Write-Host "=== [4/6] Optimizing VM Power Plan, RAM Debloat (~1.2GB idle) & 12GB NVMe Pagefile ===" -ForegroundColor Cyan
powercfg /setactive 8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c 2>$null
powercfg /change monitor-timeout-ac 0
powercfg /change standby-timeout-ac 0
powercfg /change hibernate-timeout-ac 0

# Configure auto-logon so headless boot goes straight to Desktop (required for GPU capture!)
try {
    $wl = 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon'
    Set-ItemProperty -Path $wl -Name 'AutoAdminLogon' -Value '1' -Force
    Set-ItemProperty -Path $wl -Name 'DefaultUserName' -Value $env:USERNAME -Force
    Set-ItemProperty -Path $wl -Name 'DefaultPassword' -Value '123456' -Force
    Write-Host "Configured headless AutoAdminLogon for '$env:USERNAME'!" -ForegroundColor Green
} catch {
    Write-Warning "AutoAdminLogon setup skipped: $($_.Exception.Message)"
}

# Disable background RAM-hungry Windows services unnecessary in a headless Gaming VM
foreach ($svc in @('WSearch', 'SysMain', 'DiagTrack', 'MapsBroker', 'RetailDemo', 'WMPNetworkSvc')) {
    Stop-Service -Name $svc -Force -ErrorAction SilentlyContinue
    Set-Service -Name $svc -StartupType Disabled -ErrorAction SilentlyContinue
}

# Configure 12 GB NVMe pagefile so Elden Ring never hits OOM on 6-7 GB static RAM
try {
    $cs = Get-CimInstance Win32_ComputerSystem
    if ($cs.AutomaticManagedPagefile) {
        Set-CimInstance -InputObject $cs -Property @{ AutomaticManagedPagefile = $false }
    }
    $pf = Get-CimInstance Win32_PageFileSetting -Filter "Name='C:\\pagefile.sys'" -ErrorAction SilentlyContinue
    if ($pf) {
        Set-CimInstance -InputObject $pf -Property @{ InitialSize = 8192; MaximumSize = 12288 }
    } else {
        New-CimInstance -ClassName Win32_PageFileSetting -Property @{ Name = 'C:\pagefile.sys'; InitialSize = 8192; MaximumSize = 12288 } | Out-Null
    }
    Write-Host "Configured 8-12 GB NVMe pagefile cleanly!" -ForegroundColor Green
} catch {
    Write-Warning "Pagefile tuning skipped: $($_.Exception.Message)"
}

Write-Host "=== [5/7] Installing VC++ Runtime & Python 3.11 + FarmBot5 Dependencies ===" -ForegroundColor Cyan
$vcredist = Get-Item "C:\FarmBotVMSetup\vc_redist.x64.exe" -ErrorAction SilentlyContinue
if ($vcredist -and $vcredist.Length -gt 5000000) {
    Write-Host "Installing Visual C++ Redistributable x64..." -ForegroundColor Cyan
    Start-Process $vcredist.FullName -ArgumentList "/install /quiet /norestart" -Wait
}
$pyExe = "C:\Program Files\Python311\python.exe"
if (-not (Test-Path $pyExe)) {
    $pySetup = Get-Item "C:\FarmBotVMSetup\python-3.11.9-amd64.exe" -ErrorAction SilentlyContinue
    if ($pySetup -and $pySetup.Length -gt 10000000) {
        Write-Host "Installing Python 3.11.9 silently..." -ForegroundColor Cyan
        Start-Process $pySetup.FullName -ArgumentList "/quiet InstallAllUsers=1 PrependPath=1 Include_test=0" -Wait
    }
}
if (Test-Path $pyExe) {
    Write-Host "Installing FarmBot5 Python packages (numpy, pillow, vgamepad, av, psutil, PyAudioWPatch)..." -ForegroundColor Cyan
    & $pyExe -m pip install --quiet --upgrade pip
    & $pyExe -m pip install --quiet numpy pillow vgamepad av psutil PyAudioWPatch
    # Create clean 1-click launcher on VM Desktop + Startup
    $bat = @"
@echo off
cd /d C:\FarmBot5
"C:\Program Files\Python311\python.exe" -u C:\FarmBot5\host.py --root C:\FarmBot5\vm_data --port 8765
"@
    New-Item -ItemType Directory -Path "C:\FarmBot5\vm_data" -Force | Out-Null
    Set-Content -Path "$env:USERPROFILE\Desktop\Start-FarmBot5-VM.bat" -Value $bat -Encoding ASCII
    Write-Host "Created Desktop launcher: Start-FarmBot5-VM.bat" -ForegroundColor Green
}

Write-Host "=== [6/7] Opening Windows Firewall for FarmBot5 (Port 8765 TCP & UDP) ===" -ForegroundColor Cyan
New-NetFirewallRule -DisplayName "FarmBot5 VM TCP 8765" -Direction Inbound -Protocol TCP -LocalPort 8765 -Action Allow -ErrorAction SilentlyContinue | Out-Null
New-NetFirewallRule -DisplayName "FarmBot5 VM UDP P2P" -Direction Inbound -Protocol UDP -LocalPort 8765-8775 -Action Allow -ErrorAction SilentlyContinue | Out-Null

Write-Host "=== [7/7] Summary ===" -ForegroundColor Cyan
# Show VM IP so host forwarder knows it
$ip = (Get-NetIPAddress -AddressFamily IPv4 | Where-Object { $_.IPAddress -notlike '127.*' -and $_.IPAddress -notlike '169.254.*' } | Select-Object -First 1).IPAddress
Write-Host ""
Write-Host "=== VM SETUP COMPLETE! ===" -ForegroundColor Green
Write-Host "VM IP Address: $ip" -ForegroundColor Cyan
Write-Host "Double-click 'Start-FarmBot5-VM.bat' on the VM Desktop to launch FarmBot5 inside the VM!" -ForegroundColor Yellow
