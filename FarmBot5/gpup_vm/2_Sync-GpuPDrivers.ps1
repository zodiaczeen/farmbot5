<#
.SYNOPSIS
  Step 2: Injects your host's EXACT NVIDIA RTX 3050 GPU-P driver files + NVENC DLLs into FarmBotGamingVM,
          and stages Virtual Display Driver (1080p60), ViGEmBus, and FarmBot5 into C:\FarmBotVMSetup inside the VM.
  Also re-run this script anytime you update your host NVIDIA GPU driver in the future!
#>
[CmdletBinding()]
param(
    [string]$VMName = "FarmBotGamingVM",
    [string]$PayloadDir = "D:\HyperV\payload",
    [string]$FarmBotDir = "D:\github\cocbot-v6\FarmBot5"
)

$ErrorActionPreference = "Stop"

$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
    Write-Error "Please run this script in Terminal (Admin)!"
    exit 1
}

$vm = Get-VM -Name $VMName -ErrorAction Stop
if ($vm.State -ne "Off") {
    Write-Host "Stopping '$VMName' cleanly before mounting VHDX..." -ForegroundColor Yellow
    Stop-VM -Name $VMName -Force
    Start-Sleep -Seconds 3
}

# Eject install ISO if still attached so VM boots straight to Windows
Get-VMDvdDrive -VMName $VMName | Where-Object { $_.Path } | Set-VMDvdDrive -Path $null -ErrorAction SilentlyContinue

$vhdxPath = (Get-VMHardDiskDrive -VMName $VMName | Select-Object -First 1).Path
Write-Host "Mounting VHDX: $vhdxPath" -ForegroundColor Cyan

$mounted = $false
try {
    Mount-VHD -Path $vhdxPath -ErrorAction Stop
    $mounted = $true
    Start-Sleep -Seconds 2

    $disk = Get-VHD -Path $vhdxPath | Get-Disk
    $winPart = $disk | Get-Partition | Where-Object { $_.DriveLetter } | Where-Object {
        Test-Path "$($_.DriveLetter):\Windows\System32"
    } | Select-Object -First 1

    if (-not $winPart) {
        # Assign a temporary drive letter to the largest NTFS partition
        $cand = $disk | Get-Partition | Where-Object { $_.Type -eq "Basic" -or $_.GptType -eq "{ebd0a0a2-b9e5-4433-87c0-68b6b72699c7}" } | Sort-Object Size -Descending | Select-Object -First 1
        if ($cand) {
            Add-PartitionAccessPath -DiskNumber $cand.DiskNumber -PartitionNumber $cand.PartitionNumber -AssignDriveLetter
            Start-Sleep -Seconds 1
            $winPart = Get-Partition -DiskNumber $cand.DiskNumber -PartitionNumber $cand.PartitionNumber
        }
    }

    if (-not $winPart -or -not (Test-Path "$($winPart.DriveLetter):\Windows\System32")) {
        throw "Could not find installed Windows partition inside VHDX! Make sure Windows 11 installation finished first."
    }

    $vmDrive = "$($winPart.DriveLetter):"
    Write-Host "Mounted VM Windows partition at $vmDrive" -ForegroundColor Green

    # 1. Locate active host NVIDIA RTX DriverStore package (with NVENC)
    $hostStore = "C:\Windows\System32\DriverStore\FileRepository"
    $vmHostStore = "$vmDrive\Windows\System32\HostDriverStore\FileRepository"
    New-Item -ItemType Directory -Path $vmHostStore -Force | Out-Null

    $nvFolders = Get-ChildItem -Path $hostStore -Directory -Filter "nv*" | Where-Object {
        Test-Path (Join-Path $_.FullName "nvEncodeAPI64.dll")
    }
    if (-not $nvFolders) {
        $nvFolders = Get-ChildItem -Path $hostStore -Directory | Where-Object {
            $_.Name -match '^nv(_disp|dmi|lti|hmi|aki|ami|bli|cvi|fmi|gbi|hwi|lwi|msi|pdi|smi|tfi|zoi)'
        }
    }
    if (-not $nvFolders) {
        throw "Could not find NVIDIA display driver folder in $hostStore!"
    }

    foreach ($folder in $nvFolders) {
        $dest = Join-Path $vmHostStore $folder.Name
        Write-Host "Syncing NVIDIA DriverStore: $($folder.Name) -> $dest" -ForegroundColor Cyan
        New-Item -ItemType Directory -Path $dest -Force | Out-Null
        robocopy $folder.FullName $dest /MIR /R:1 /W:1 /NFL /NDL /NJH /NJS | Out-Null
    }

    # 2. Copy host System32\nv* and SysWOW64\nv* DLLs (includes nvEncodeAPI64.dll, nvapi64.dll, nvcuda.dll, nvidia-smi.exe)
    Write-Host "Copying System32\nv* and SysWOW64\nv* DLLs..." -ForegroundColor Cyan
    Get-ChildItem "C:\Windows\System32\nv*" -File -ErrorAction SilentlyContinue | ForEach-Object {
        Copy-Item $_.FullName "$vmDrive\Windows\System32\$($_.Name)" -Force
    }
    if (Test-Path "C:\Windows\SysWOW64") {
        Get-ChildItem "C:\Windows\SysWOW64\nv*" -File -ErrorAction SilentlyContinue | ForEach-Object {
            Copy-Item $_.FullName "$vmDrive\Windows\SysWOW64\$($_.Name)" -Force
        }
    }

    # 3. Stage VM Setup Payload (Virtual Display Driver, ViGEmBus, FarmBot5 native worker, inside-VM script)
    $vmSetup = "$vmDrive\FarmBotVMSetup"
    New-Item -ItemType Directory -Path $vmSetup -Force | Out-Null
    if (Test-Path $PayloadDir) {
        Write-Host "Staging driver payloads into $vmSetup..." -ForegroundColor Cyan
        Copy-Item "$PayloadDir\*" $vmSetup -Recurse -Force
    }
    Copy-Item (Join-Path $PSScriptRoot "3_Install-InsideVM.ps1") "$vmSetup\3_Install-InsideVM.ps1" -Force

    # Stage FarmBot5 portable app + native NVENC worker into VM C:\FarmBot5
    $vmFarmBot = "$vmDrive\FarmBot5"
    New-Item -ItemType Directory -Path $vmFarmBot -Force | Out-Null
    Write-Host "Staging FarmBot5 into $vmFarmBot..." -ForegroundColor Cyan
    robocopy $FarmBotDir $vmFarmBot /E /XD .git __pycache__ android_native cloudflare_worker build dist Output gpup_vm /XF *.apk *.log /R:1 /W:1 /NFL /NDL /NJH /NJS | Out-Null
    # Ensure native NVENC worker binary is copied too
    if (Test-Path "$FarmBotDir\bin\farmbot7_nvenc.exe") {
        New-Item -ItemType Directory -Path "$vmFarmBot\bin" -Force | Out-Null
        Copy-Item "$FarmBotDir\bin\farmbot7_nvenc.exe" "$vmFarmBot\bin\farmbot7_nvenc.exe" -Force
    }

    Write-Host ""
    Write-Host "=== RTX 3050 GPU-P DRIVERS & VM PAYLOAD SYNCED! ===" -ForegroundColor Green
}
finally {
    if ($mounted) {
        Write-Host "Dismounting VHDX..." -ForegroundColor Cyan
        Dismount-VHD -Path $vhdxPath
    }
}

Write-Host "Starting '$VMName' now..." -ForegroundColor Green
Start-VM -Name $VMName
Write-Host ""
Write-Host "Next steps INSIDE the VM:" -ForegroundColor Yellow
Write-Host "  1. Open Terminal (Admin) inside the VM and run:"
Write-Host "     powershell -ExecutionPolicy Bypass -File C:\FarmBotVMSetup\3_Install-InsideVM.ps1"
Write-Host "  2. On your HOST PC, run Step 4 (Admin) to forward LAN port 8766 -> VM:"
Write-Host "     D:\github\cocbot-v6\FarmBot5\gpup_vm\4_Forward-VMLan.ps1"
